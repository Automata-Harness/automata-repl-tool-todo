"""Session-scoped todolist REPL-Tool.

The model drives it as ``automata.todo.*```. State is one versioned JSON file in
``$AUTOMATA_SESSION_DIR/todo.json``, written atomically by this package only.

The rules that make the list trustworthy:

* status is ``open``, ``active``, ``blocked``, ``done`` or ``cancelled``; at most
  one item is active and readiness is derived from ``depends_on`` at every read;
* ``start_item`` freezes an item's checks, kind and dependencies for its
  lifetime, so acceptance criteria cannot be weakened after a red check;
* ``complete_item`` runs every check itself in the worker's subprocess scope,
  records exit code, trimmed output and the item revision, and refuses while
  any check fails;
* an item with no checks needs a non-empty ``judgement`` rationale and is
  recorded as ``validated_by: "model"``; a checked item records
  ``validated_by: "checks"``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
STATUSES = ("open", "active", "blocked", "done", "cancelled")
KIND_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")
MAX_OUTPUT = 2000
DEFAULT_CHECK_TIMEOUT = 10.0
MAX_CHECK_TIMEOUT = 20.0
TOTAL_CHECK_BUDGET = 25.0

_UNSET = object()


def _state_path() -> Path:
    raw = os.environ.get("AUTOMATA_SESSION_DIR", "")
    if not raw.strip():
        raise ValueError(
            "AUTOMATA_SESSION_DIR is not set; the session todolist needs a session directory"
        )
    return Path(raw) / "todo.json"


def _empty() -> dict[str, Any]:
    return {"version": SCHEMA_VERSION, "next_id": 1, "active": None, "items": {}}


def _load() -> dict[str, Any]:
    path = _state_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty()
    except OSError as error:
        raise ValueError(f"cannot read {path}: {error}") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a todo state object")
    version = data.get("version")
    if version != SCHEMA_VERSION:
        raise ValueError(
            f"{path}: unsupported todo state version {version!r}; expected {SCHEMA_VERSION}"
        )
    if not isinstance(data.get("items"), dict):
        raise ValueError(f"{path}: items must be an object")
    data.setdefault("active", None)
    data.setdefault("next_id", len(data["items"]) + 1)
    return data


def _save(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(temporary, path)


def _item(state: dict[str, Any], item_id: str) -> dict[str, Any]:
    if not isinstance(item_id, str) or item_id not in state["items"]:
        raise ValueError(f"unknown todo item {item_id!r}")
    item = state["items"][item_id]
    if not isinstance(item, dict):
        raise ValueError(f"todo item {item_id!r} is corrupt")
    return item


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} must be a non-empty string")
    return value.strip()


def _kind(value: object) -> str:
    text = _text(value, "kind")
    if not KIND_PATTERN.fullmatch(text):
        raise ValueError(
            "kind must be a lowercase slug such as implement, test, bug, "
            "research, review, docs or chore"
        )
    return text


def _skills(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("skills must be a list of strings")
    out: list[str] = []
    for entry in value:
        text = _text(entry, "skills entry")
        if text not in out:
            out.append(text)
    return out


def _reaches(state: dict[str, Any], node: str, target: str, seen: set[str]) -> bool:
    if node == target:
        return True
    if node in seen:
        return False
    seen.add(node)
    current = state["items"].get(node)
    if not isinstance(current, dict):
        return False
    depends = current.get("depends_on", [])
    if not isinstance(depends, list):
        return False
    return any(_reaches(state, str(next_id), target, seen) for next_id in depends)


def _depends_on(state: dict[str, Any], item_id: str, value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("depends_on must be a list of item ids")
    out: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not raw:
            raise ValueError("depends_on entries must be item ids")
        if raw == item_id:
            raise ValueError(f"item {item_id} cannot depend on itself")
        if raw not in state["items"]:
            raise ValueError(f"unknown dependency {raw!r}")
        if raw not in out:
            out.append(raw)
    for dep in out:
        if _reaches(state, dep, item_id, set()):
            raise ValueError(f"dependency cycle: {item_id} -> {dep}")
    return out


def _normalize_checks(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("checks must be a list of check objects")
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(value, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"check {index} must be an object")
        unknown = set(raw) - {
            "kind",
            "command",
            "description",
            "expect_exit",
            "timeout_s",
        }
        if unknown:
            names = ", ".join(sorted(str(name) for name in unknown))
            raise ValueError(f"check {index} has unknown keys: {names}")
        check_kind = raw.get("kind", "command")
        if check_kind not in ("command", "test"):
            raise ValueError(f"check {index}: kind must be 'command' or 'test'")
        command = raw.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError(f"check {index}: command must be a non-empty string")
        description = raw.get("description", "")
        if not isinstance(description, str):
            raise ValueError(f"check {index}: description must be a string")
        expect_exit = raw.get("expect_exit", 0)
        if (
            isinstance(expect_exit, bool)
            or not isinstance(expect_exit, int)
            or not 0 <= expect_exit <= 255
        ):
            raise ValueError(f"check {index}: expect_exit must be an integer 0..255")
        timeout_s = raw.get("timeout_s", DEFAULT_CHECK_TIMEOUT)
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not 0 < float(timeout_s) <= MAX_CHECK_TIMEOUT
        ):
            raise ValueError(
                f"check {index}: timeout_s must be > 0 and <= {MAX_CHECK_TIMEOUT:g}"
            )
        out.append(
            {
                "id": f"c{index}",
                "kind": check_kind,
                "description": description.strip(),
                "command": command.strip(),
                "expect_exit": expect_exit,
                "timeout_s": float(timeout_s),
            }
        )
    return out


def _trim(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    return f"... [truncated {len(text) - MAX_OUTPUT} chars]\n" + text[-MAX_OUTPUT:]


def _run_check(check: dict[str, Any], timeout: float) -> dict[str, Any]:
    command = str(check["command"])
    output_path = _state_path().parent / f".todo-check-{os.getpid()}.log"
    timed_out = False
    raw_output = ""
    try:
        with open(output_path, "wb") as sink:
            process = subprocess.Popen(
                command,
                shell=True,
                stdout=sink,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    process.kill()
                process.wait()
        raw_output = output_path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        return {
            "passed": False,
            "exit_code": None,
            "timed_out": False,
            "output": _trim(f"failed to run check: {error}"),
            "command": command,
            "timeout_s": timeout,
        }
    finally:
        with contextlib.suppress(OSError):
            output_path.unlink()
    exit_code = process.returncode
    passed = (not timed_out) and exit_code == int(check["expect_exit"])
    return {
        "passed": passed,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "output": _trim(raw_output or ""),
        "command": command,
        "timeout_s": timeout,
    }


def _derived(state: dict[str, Any], item: dict[str, Any]) -> tuple[bool, list[str]]:
    depends = item.get("depends_on", [])
    blocked_by: list[str] = []
    if isinstance(depends, list):
        for dep in depends:
            other = state["items"].get(str(dep))
            if not isinstance(other, dict) or other.get("status") != "done":
                blocked_by.append(str(dep))
    ready = item.get("status") == "open" and not blocked_by
    return ready, blocked_by


def _public(
    state: dict[str, Any], item_id: str, item: dict[str, Any]
) -> dict[str, Any]:
    ready, blocked_by = _derived(state, item)
    public = dict(item)
    public["id"] = item_id
    public["active"] = state.get("active") == item_id
    public["ready"] = ready
    public["blocked_by"] = blocked_by
    return public


def _counts(state: dict[str, Any]) -> dict[str, int]:
    counts = {status: 0 for status in STATUSES}
    for item in state["items"].values():
        status = item.get("status", "open") if isinstance(item, dict) else "open"
        counts[str(status)] = counts.get(str(status), 0) + 1
    return counts


def _description(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("description must be a string")
    return value.strip()


def list_items() -> dict[str, Any]:
    """Return the session todolist with counts, active id and derived readiness."""
    state = _load()
    items = [
        _public(state, item_id, item)
        for item_id, item in state["items"].items()
        if isinstance(item, dict)
    ]
    return {
        "active": state.get("active"),
        "counts": _counts(state),
        "items": items,
    }


def show_item(item_id: str) -> dict[str, Any]:
    """Return one todo item with checks, results and derived readiness.

    Args:
        item_id: The item id, such as `t1`.
    """
    state = _load()
    item = _item(state, item_id)
    return _public(state, item_id, item)


def add_item(
    title: str,
    kind: str = "implement",
    description: str = "",
    skills: list[str] | None = None,
    depends_on: list[str] | None = None,
    checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Add an open item and return it with its assigned id.

    Args:
        title: The short title of the item.
        kind: A lowercase slug such as `implement`, `test` or `bug`.
        description: The technical write-up of the work.
        skills: Names to activate when the item starts.
        depends_on: Item ids that must be done before the item can start.
        checks: Check objects the tool runs at completion; each carries
            `command`, optional `kind`, `description`, `expect_exit` and
            `timeout_s`.
    """
    state = _load()
    number = int(state.get("next_id", 1))
    item_id = f"t{number}"
    item = {
        "title": _text(title, "title"),
        "kind": _kind(kind),
        "description": _description(description),
        "skills": _skills(skills),
        "depends_on": _depends_on(state, item_id, depends_on),
        "status": "open",
        "revision": 1,
        "frozen": False,
        "checks": _normalize_checks(checks),
        "results": {},
        "judgement": None,
        "validated_by": None,
        "blocked_reason": None,
        "parent": None,
    }
    state["items"][item_id] = item
    state["next_id"] = number + 1
    _save(state)
    return _public(state, item_id, item)


def update_item(
    item_id: str,
    *,
    title: object = _UNSET,
    kind: object = _UNSET,
    description: object = _UNSET,
    skills: object = _UNSET,
    depends_on: object = _UNSET,
    checks: object = _UNSET,
) -> dict[str, Any]:
    """Update an item's content before it is started.

    Once ``start_item`` has frozen an item, its ``kind``, ``depends_on`` and
    ``checks`` are immutable; to change acceptance criteria cancel the item and
    add a new one. Title, description and skills stay editable.

    Args:
        item_id: The item id to update.
        title: Replacement title.
        kind: Replacement lowercase kind slug.
        description: Replacement technical write-up.
        skills: Replacement skill names.
        depends_on: Replacement dependency ids.
        checks: Replacement check objects.
    """
    state = _load()
    item = _item(state, item_id)
    if item.get("status") in ("done", "cancelled"):
        raise ValueError(f"{item_id} is {item.get('status')} and cannot be updated")
    fields = {
        "title": title,
        "kind": kind,
        "description": description,
        "skills": skills,
        "depends_on": depends_on,
        "checks": checks,
    }
    if all(value is _UNSET for value in fields.values()):
        raise ValueError("update_item needs at least one field to change")
    frozen = bool(item.get("frozen"))
    if frozen:
        protected = [
            name
            for name in ("kind", "depends_on", "checks")
            if fields[name] is not _UNSET
        ]
        if protected:
            raise ValueError(
                f"{item_id} is frozen after start; cannot change "
                + ", ".join(protected)
            )
    if title is not _UNSET:
        item["title"] = _text(title, "title")
    if kind is not _UNSET:
        item["kind"] = _kind(kind)
    if description is not _UNSET:
        item["description"] = _description(description)
    if skills is not _UNSET:
        item["skills"] = _skills(skills)
    if depends_on is not _UNSET:
        item["depends_on"] = _depends_on(state, item_id, depends_on)
    if checks is not _UNSET:
        item["checks"] = _normalize_checks(checks)
    item["revision"] = int(item.get("revision", 1)) + 1
    item["results"] = {}
    _save(state)
    return _public(state, item_id, item)


def start_item(item_id: str) -> dict[str, Any]:
    """Start one ready item and freeze its acceptance criteria.

    Args:
        item_id: The item id to start.
    """
    state = _load()
    item = _item(state, item_id)
    if item.get("status") != "open":
        raise ValueError(f"{item_id} is {item.get('status')}, not open")
    active = state.get("active")
    if isinstance(active, str) and active in state["items"] and active != item_id:
        raise ValueError(
            f"{active} is already active; complete, block or cancel it before starting {item_id}"
        )
    _, blocked_by = _derived(state, item)
    if blocked_by:
        details = ", ".join(
            f"{dep} ({state['items'].get(dep, {}).get('status', 'missing')})"
            for dep in blocked_by
        )
        raise ValueError(f"{item_id} is not ready; waiting on {details}")
    item["status"] = "active"
    item["frozen"] = True
    state["active"] = item_id
    _save(state)
    return _public(state, item_id, item)


def block_item(item_id: str, reason: str) -> dict[str, Any]:
    """Block an open or active item with a non-empty reason.

    Args:
        item_id: The item id to block.
        reason: Why the item cannot proceed; must be non-empty.
    """
    state = _load()
    item = _item(state, item_id)
    if item.get("status") not in ("open", "active"):
        raise ValueError(f"{item_id} is {item.get('status')}, not open or active")
    text = _text(reason, "reason")
    if state.get("active") == item_id:
        state["active"] = None
    item["status"] = "blocked"
    item["blocked_reason"] = text
    _save(state)
    return _public(state, item_id, item)


def unblock_item(item_id: str) -> dict[str, Any]:
    """Return a blocked item to open, preserving its checks and results.

    Args:
        item_id: The blocked item id to unblock.
    """
    state = _load()
    item = _item(state, item_id)
    if item.get("status") != "blocked":
        raise ValueError(f"{item_id} is {item.get('status')}, not blocked")
    item["status"] = "open"
    item["blocked_reason"] = None
    _save(state)
    return _public(state, item_id, item)


def complete_item(item_id: str, judgement: str = "") -> dict[str, Any]:
    """Run every check and complete the active item only when all pass.

    With no checks, ``judgement`` must carry the model's non-empty rationale;
    the item is then recorded with ``validated_by: "model"`` rather than
    ``"checks"``. A failed check records its result and refuses completion,
    leaving the item active.

    Args:
        item_id: The active item id to complete.
        judgement: Why an unchecked item is complete; required only with no checks.
    """
    state = _load()
    item = _item(state, item_id)
    if state.get("active") != item_id or item.get("status") != "active":
        raise ValueError(f"{item_id} is not the active item")
    revision = int(item.get("revision", 1))
    checks = item.get("checks", [])
    if not isinstance(checks, list):
        checks = []
    if checks:
        results: dict[str, Any] = {}
        failed: list[str] = []
        started = time.monotonic()
        for check in checks:
            if not isinstance(check, dict):
                raise ValueError(f"{item_id} has a corrupt check entry")
            check_id = str(check.get("id", "c?"))
            remaining = TOTAL_CHECK_BUDGET - (time.monotonic() - started)
            if remaining <= 0.05:
                result = {
                    "passed": False,
                    "exit_code": None,
                    "timed_out": True,
                    "output": "total check budget exhausted",
                    "command": str(check.get("command", "")),
                    "timeout_s": 0.0,
                }
            else:
                timeout = min(
                    float(check.get("timeout_s", DEFAULT_CHECK_TIMEOUT)), remaining
                )
                result = _run_check(check, timeout)
            result["revision"] = revision
            results[check_id] = result
            if not result["passed"]:
                failed.append(check_id)
        item["results"] = results
        if failed:
            _save(state)
            first = results[failed[0]]
            detail = (
                "timed out"
                if first.get("timed_out")
                else f"exit {first.get('exit_code')}"
            )
            raise ValueError(
                f"{item_id} cannot complete: failed checks {', '.join(failed)} "
                f"({failed[0]}: {detail}; command: {first.get('command')})"
            )
        item["validated_by"] = "checks"
        item["judgement"] = None
    else:
        if not isinstance(judgement, str) or not judgement.strip():
            raise ValueError(
                f"{item_id} has no checks; complete_item needs a non-empty judgement rationale"
            )
        item["judgement"] = {
            "rationale": judgement.strip(),
            "revision": revision,
        }
        item["validated_by"] = "model"
        item["results"] = {}
    item["status"] = "done"
    item["blocked_reason"] = None
    state["active"] = None
    _save(state)
    return _public(state, item_id, item)


def cancel_item(item_id: str) -> dict[str, Any]:
    """Cancel an open, active or blocked item, keeping the record.

    Args:
        item_id: The item id to cancel.
    """
    state = _load()
    item = _item(state, item_id)
    if item.get("status") in ("done", "cancelled"):
        raise ValueError(f"{item_id} is {item.get('status')} and cannot be cancelled")
    if state.get("active") == item_id:
        state["active"] = None
    item["status"] = "cancelled"
    item["blocked_reason"] = None
    _save(state)
    return _public(state, item_id, item)
