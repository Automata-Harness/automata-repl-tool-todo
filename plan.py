# SPDX-License-Identifier: MIT OR Apache-2.0
"""Workspace plan, ADR and parallel task state for the todo REPL-Tool.

Plan state lives at `.replen/plans/<name>.json` under the workspace root.
It carries the plan header, one-decision ADRs, tasks/epics, evidence records
and replan requests. This module owns every plan-mode operation; todo.py
exposes the typed tool functions.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Generator

PLAN_KINDS = (
    "implementation",
    "verification",
    "observation",
    "explorer",
    "research",
    "benchmark",
    "profiling",
    "user-review",
    "epic",
)
LEAF_KINDS = PLAN_KINDS[:-1]
EPIC_KINDS = ("epic",)
EPIC_SIZES = ("M", "L", "XL")
ADR_STATUSES = ("draft", "proposed", "accepted", "rejected", "deprecated", "superseded")
EVIDENCE_KINDS = (
    "command",
    "test",
    "artifact",
    "metric",
    "citation",
    "decision",
    "report",
)
OFFSCREEN_RENDER_MODES = ("offscreen", "headless", "virtual-display")
ISOLATION_KEYS = ("home", "state_dir", "network")
SCENARIO_KEYS = ("name", "seed", "setup", "steps", "screenshots", "teardown")
STEP_KEYS = ("tool", "args", "expect", "screenshot")
RUBRIC_KEYS = ("D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8")
AFFECT_TYPES = ("path", "package", "entity", "resource", "api", "data")
TASK_STATUSES = ("open", "active", "blocked", "done", "cancelled")

DEFAULT_GIT = {
    "target_branch": "main",
    "worktree_mode": "per-task",
    "integration": "rebase",
    "commit_format": "angular",
    "push": False,
}
GIT_KEYS = set(DEFAULT_GIT) | {"branch_prefix"}
MAX_OUTPUT = 2000
MAX_EVIDENCE_TIMEOUT = 3600.0
SLUG = re.compile(r"^[a-z][a-z0-9-]*$")
ADR_ID = re.compile(r"^ADR-[0-9]{3,}$")
_UNSET = object()


def workspace_root() -> Path:
    """Return the workspace root directory."""
    return Path.cwd().resolve()


def _plan_name(name: object) -> str:
    if not isinstance(name, str) or not name.strip():
        return "default"
    text = name.strip()
    if not SLUG.fullmatch(text):
        raise ValueError("plan name must be a lowercase slug such as default")
    return text


def plan_path(name: str) -> Path:
    """Return the JSON state path for one plan name."""
    return workspace_root() / ".replen" / "plans" / f"{_plan_name(name)}.json"


def _default_plan(name: str) -> dict[str, Any]:
    return {
        "version": 1,
        "kind": "replen.todo.plan",
        "plan": name,
        "revision": 1,
        "status": "draft",
        "meta": {
            "goal": "",
            "success_criteria": [],
            "constraints": [],
            "non_goals": [],
            "git": dict(DEFAULT_GIT),
            "max_parallel": 4,
            "environment_policy": "",
        },
        "adrs": {},
        "next_adr": 1,
        "items": {},
        "next_id": 1,
        "acceptances": [],
        "replans": [],
        "next_replan": 1,
    }


@contextlib.contextmanager
def _plan_lock(name: str) -> Generator[None]:
    path = plan_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _load(name: str) -> dict[str, Any]:
    path = plan_path(name)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _default_plan(name)
    except OSError as error:
        raise ValueError(f"cannot read {path}: {error}") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(data, dict) or data.get("kind") != "replen.todo.plan":
        raise ValueError(f"{path} is not a plan state document")
    if data.get("version") != 1:
        raise ValueError(
            f"{path}: unsupported plan state version {data.get('version')!r}"
        )
    defaults = _default_plan(name)
    for key, value in defaults.items():
        data.setdefault(key, value)
    if isinstance(data.get("meta"), dict):
        meta = data["meta"]
        for key, value in defaults["meta"].items():
            meta.setdefault(key, copy.deepcopy(value))
        if isinstance(meta.get("git"), dict):
            for key, value in DEFAULT_GIT.items():
                meta["git"].setdefault(key, value)
    return data


def _save(name: str, data: dict[str, Any]) -> None:
    path = plan_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary.replace(path)
    _write_session_pointer(name, path)


def _write_session_pointer(name: str, plan_file: Path) -> None:
    """Link this plan to the session that wrote it.

    The todolist panel is session-scoped and the plan is workspace-scoped. The
    pointer is the one file that says which plan belongs to the session; it is
    a view, never a second copy of the plan. A session that has no plan tools
    writes no pointer.
    """
    raw = os.environ.get("REPLEN_SESSION_DIR", "")
    if not raw.strip():
        return
    session = Path(raw)
    try:
        relative = plan_file.relative_to(workspace_root()).as_posix()
    except ValueError:
        relative = str(plan_file)
    pointer = {
        "version": 1,
        "kind": "replen.todo.session-plan",
        "plan": name,
        "path": relative,
    }
    target = session / "plan.json"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(
            json.dumps(pointer, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        temporary.replace(target)
    except OSError as error:
        raise ValueError(
            f"the plan was written to {plan_file}, but the session link at "
            f"{target} failed: {error}"
        ) from error


def _as_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} must be a non-empty string")
    return value.strip()


def _str_list(value: object, what: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{what} must be a list of strings")
    out: list[str] = []
    for entry in value:
        text = _text(entry, f"{what} entry")
        if text not in out:
            out.append(text)
    return out


def _trim(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    return f"... [truncated {len(text) - MAX_OUTPUT} chars]\n" + text[-MAX_OUTPUT:]


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


_RUNTIME_ITEM_KEYS = {
    "status",
    "revision",
    "frozen",
    "results",
    "judgement",
    "validated_by",
    "blocked_reason",
    "blocked_code",
    "blocked_details",
    "evidence_records",
    "claims",
    "current_claim",
    "user_review",
    "reopenings",
    "completed_sha",
}


def _item_content(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k not in _RUNTIME_ITEM_KEYS}


def _adr_content(adr: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in adr.items()
        if k not in ("attestation", "user_decision", "content_hash", "status")
    }


def _adr_hash(adr: dict[str, Any]) -> str:
    return _sha256(_adr_content(adr))


def plan_hash(plan: dict[str, Any]) -> str:
    """Return the deterministic content hash of one plan state."""
    payload = {
        "plan": plan.get("plan", "default"),
        "revision": int(plan.get("revision", 1)),
        "meta": plan.get("meta", {}),
        "adrs": {
            adr_id: _adr_content(adr)
            for adr_id, adr in sorted(plan.get("adrs", {}).items())
            if isinstance(adr, dict)
        },
        "items": {
            item_id: _item_content(item)
            for item_id, item in sorted(plan.get("items", {}).items())
            if isinstance(item, dict)
        },
    }
    return _sha256(payload)


def _require_draft(plan: dict[str, Any]) -> None:
    if plan.get("status") == "accepted":
        raise ValueError(
            f"plan {plan.get('plan')!r} is accepted; call open_revision before editing"
        )


def _require_accepted(plan: dict[str, Any]) -> None:
    if plan.get("status") != "accepted":
        raise ValueError(f"plan {plan.get('plan')!r} is not accepted yet")
    acceptances = plan.get("acceptances", [])
    if not isinstance(acceptances, list) or not acceptances:
        raise ValueError(f"plan {plan.get('plan')!r} has no acceptance record")
    latest = acceptances[-1]
    expected = latest.get("hash") if isinstance(latest, dict) else None
    if expected != plan_hash(plan):
        raise ValueError(
            "plan content does not match its accepted revision hash; open_revision and accept"
        )


def _public_plan(plan: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(plan)
    out["hash"] = plan_hash(plan)
    out["accepted"] = plan.get("status") == "accepted"
    out["adrs"] = {
        adr_id: _public_adr(adr)
        for adr_id, adr in sorted(plan.get("adrs", {}).items())
        if isinstance(adr, dict)
    }
    out["items"] = {
        item_id: _public_item(plan, item_id, item)
        for item_id, item in sorted(plan.get("items", {}).items())
        if isinstance(item, dict)
    }
    return out


def _public_adr(adr: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(adr)
    out["hash"] = _adr_hash(adr)
    return out


def _item(state: dict[str, Any], item_id: str) -> dict[str, Any]:
    if not isinstance(item_id, str) or item_id not in state["items"]:
        raise ValueError(f"unknown task {item_id!r}")
    item = state["items"][item_id]
    if not isinstance(item, dict):
        raise ValueError(f"task {item_id!r} is corrupt")
    return item


def _adr(state: dict[str, Any], adr_id: str) -> dict[str, Any]:
    if not isinstance(adr_id, str) or adr_id not in state["adrs"]:
        raise ValueError(f"unknown ADR {adr_id!r}")
    adr = state["adrs"][adr_id]
    if not isinstance(adr, dict):
        raise ValueError(f"ADR {adr_id!r} is corrupt")
    return adr


def plan_get(plan: str = "default") -> dict[str, Any]:
    """Return the plan header, ADR and task summaries and current content hash."""
    name = _plan_name(plan)
    state = _load(name)
    return _public_plan(state)


def plan_set_meta(
    goal: str,
    success_criteria: list[str],
    constraints: list[str] | None = None,
    non_goals: list[str] | None = None,
    git: dict[str, Any] | None = None,
    max_parallel: int = 4,
    environment_policy: object = "",
    plan: str = "default",
) -> dict[str, Any]:
    """Set the plan goal, success checks, constraints, git policy and parallelism."""
    name = _plan_name(plan)
    goal_text = _text(goal, "goal")
    criteria = _str_list(success_criteria, "success_criteria")
    if not criteria:
        raise ValueError("success_criteria must name at least one checkable criterion")
    if isinstance(max_parallel, bool) or not isinstance(max_parallel, int):
        raise ValueError("max_parallel must be an integer")
    if not 1 <= max_parallel <= 16:
        raise ValueError("max_parallel must be between 1 and 16")
    with _plan_lock(name):
        state = _load(name)
        _require_draft(state)
        merged_git = dict(DEFAULT_GIT)
        existing_git = state.get("meta", {}).get("git")
        if isinstance(existing_git, dict):
            merged_git.update(existing_git)
        if git is not None:
            if not isinstance(git, dict):
                raise ValueError("git must be an object")
            unknown = set(git) - GIT_KEYS
            if unknown:
                raise ValueError("git has unknown keys: " + ", ".join(sorted(unknown)))
            merged_git.update(git)
        if merged_git.get("integration") != "rebase":
            raise ValueError(
                "integration must be 'rebase'; this workflow rebases everywhere"
            )
        if merged_git.get("worktree_mode") not in ("per-task", "target-tree"):
            raise ValueError("worktree_mode must be 'per-task' or 'target-tree'")
        _text(merged_git.get("target_branch"), "git.target_branch")
        _text(merged_git.get("commit_format"), "git.commit_format")
        if not isinstance(merged_git.get("push"), bool):
            raise ValueError("git.push must be a boolean")
        meta = {
            "goal": goal_text,
            "success_criteria": criteria,
            "constraints": _str_list(constraints, "constraints"),
            "non_goals": _str_list(non_goals, "non_goals"),
            "git": merged_git,
            "max_parallel": max_parallel,
            "environment_policy": (
                environment_policy.strip()
                if isinstance(environment_policy, str)
                else ""
            ),
        }
        state["meta"] = meta
        _save(name, state)
        return _public_plan(state)


def _normalize_options(
    value: object, *, immediate: bool = True
) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("options must be a list of objects")
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(value, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"option {index} must be an object")
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"option {index}: name must be a non-empty string")
        option = copy.deepcopy(raw)
        option["name"] = name.strip()
        for key in ("pros", "cons", "neutral"):
            if key in option:
                option[key] = _str_list(option[key], f"option {name}.{key}")
        out.append(option)
    if immediate and len(out) < 2:
        raise ValueError("an ADR needs at least two credible options")
    return out


def _normalize_consequences(value: object) -> dict[str, list[str]]:
    if value is None:
        return {"good": [], "bad": [], "stakeholders": []}
    if isinstance(value, list):
        value = {"good": value}
    if not isinstance(value, dict):
        raise ValueError(
            "consequences must be an object or a list of good consequences"
        )
    return {
        "good": _str_list(value.get("good"), "consequences.good"),
        "bad": _str_list(value.get("bad"), "consequences.bad"),
        "stakeholders": _str_list(
            value.get("stakeholders"), "consequences.stakeholders"
        ),
    }


def _normalize_assumptions(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("assumptions must be a list")
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(value, start=1):
        item = {"statement": raw} if isinstance(raw, str) else raw
        if not isinstance(item, dict):
            raise ValueError(f"assumption {index} must be a string or object")
        statement = _text(item.get("statement"), f"assumption {index}.statement")
        entry: dict[str, Any] = {"statement": statement}
        if item.get("verification") is not None:
            entry["verification"] = _text(
                item.get("verification"), f"assumption {index}.verification"
            )
        if item.get("accepted_risk") is True:
            entry["accepted_risk"] = True
        out.append(entry)
    return out


def _normalize_affects(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("affects must be a list of typed matchers")
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(value, start=1):
        item = {"type": "path", "pattern": raw} if isinstance(raw, str) else raw
        if not isinstance(item, dict):
            raise ValueError(f"affects {index} must be a string or object")
        kind = item.get("type")
        pattern = item.get("pattern")
        if kind not in AFFECT_TYPES:
            raise ValueError(
                f"affects {index}: type must be one of {', '.join(AFFECT_TYPES)}"
            )
        pattern_text = _text(pattern, f"affects {index}.pattern")
        entry: dict[str, Any] = {"type": kind, "pattern": pattern_text}
        if item.get("note") is not None:
            entry["note"] = str(item["note"])
        out.append(entry)
    return out


def _normalize_sources(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("sources must be a list")
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(value, start=1):
        item = {"identifier": raw} if isinstance(raw, str) else raw
        if not isinstance(item, dict):
            raise ValueError(f"source {index} must be a string or object")
        identifier = _text(item.get("identifier"), f"source {index}.identifier")
        accessed = item.get("accessed_at")
        entry: dict[str, Any] = {"identifier": identifier}
        if accessed is not None:
            entry["accessed_at"] = _text(accessed, f"source {index}.accessed_at")
        out.append(entry)
    return out


def _normalize_links(value: object) -> dict[str, list[str]]:
    keys = ("supersedes", "superseded_by", "amends", "relates_to", "conflicts_with")
    out: dict[str, list[str]] = {key: [] for key in keys}
    if value is None:
        return out
    if not isinstance(value, dict):
        raise ValueError("links must be an object")
    unknown = set(value) - set(keys)
    if unknown:
        raise ValueError("links has unknown keys: " + ", ".join(sorted(unknown)))
    for key in keys:
        if value.get(key) is not None:
            out[key] = _str_list(value[key], f"links.{key}")
    return out


def _normalize_outcome(value: object) -> dict[str, Any]:
    if value is None:
        return {"chosen_option": "", "justification": ""}
    if not isinstance(value, dict):
        raise ValueError("outcome must be an object")
    chosen = value.get("chosen_option", "")
    justification = value.get("justification", "")
    if not isinstance(chosen, str) or not isinstance(justification, str):
        raise ValueError(
            "outcome.chosen_option and outcome.justification must be strings"
        )
    return {"chosen_option": chosen.strip(), "justification": justification.strip()}


def _normalize_confirmation(value: object) -> list[str]:
    return _str_list(value, "confirmation")


def _check_adr_links(
    state: dict[str, Any], adr_id: str, links: dict[str, list[str]]
) -> None:
    for key, targets in links.items():
        for target in targets:
            if target == adr_id:
                raise ValueError(f"ADR {adr_id} cannot link {key} to itself")
            if target not in state["adrs"]:
                raise ValueError(f"unknown ADR {target!r} in links.{key}")


def adr_add(
    title: str,
    context: str,
    drivers: list[str],
    options: list[dict[str, Any]],
    outcome: dict[str, Any] | None = None,
    consequences: dict[str, Any] | None = None,
    assumptions: list[dict[str, Any]] | None = None,
    revisit_triggers: list[str] | None = None,
    confirmation: list[str] | None = None,
    affects: list[dict[str, Any]] | None = None,
    reversibility: str = "unknown",
    blast_radius: str = "component",
    sources: list[dict[str, Any]] | None = None,
    links: dict[str, Any] | None = None,
    scope: object = "component",
    domain: object = "",
    plan: str = "default",
) -> dict[str, Any]:
    """Add a draft one-decision ADR and return it with a stable id and hash."""
    name = _plan_name(plan)
    if reversibility not in ("two-way-door", "one-way-door", "unknown"):
        raise ValueError("reversibility must be two-way-door, one-way-door or unknown")
    if blast_radius not in ("component", "team", "cross-team", "org"):
        raise ValueError("blast_radius must be component, team, cross-team or org")
    with _plan_lock(name):
        state = _load(name)
        _require_draft(state)
        number = int(state.get("next_adr", 1))
        adr_id = f"ADR-{number:03d}"
        while adr_id in state["adrs"]:
            number += 1
            adr_id = f"ADR-{number:03d}"
        normalized_links = _normalize_links(links)
        _check_adr_links(state, adr_id, normalized_links)
        drivers_text = _str_list(drivers, "drivers")
        if not drivers_text:
            raise ValueError("drivers must name at least one decision driver")
        adr: dict[str, Any] = {
            "id": adr_id,
            "title": _text(title, "title"),
            "status": "draft",
            "date": time.strftime("%Y-%m-%d", time.gmtime()),
            "deciders": [],
            "consulted": [],
            "informed": [],
            "context": _text(context, "context"),
            "drivers": drivers_text,
            "options": _normalize_options(options),
            "outcome": _normalize_outcome(outcome),
            "consequences": _normalize_consequences(consequences),
            "assumptions": _normalize_assumptions(assumptions),
            "revisit_triggers": _str_list(revisit_triggers, "revisit_triggers"),
            "confirmation": _normalize_confirmation(confirmation),
            "affects": _normalize_affects(affects),
            "reversibility": reversibility,
            "blast_radius": blast_radius,
            "scope": scope.strip() if isinstance(scope, str) else "component",
            "domain": domain.strip() if isinstance(domain, str) else "",
            "sources": _normalize_sources(sources),
            "links": normalized_links,
            "attestation": None,
            "user_decision": None,
        }
        adr["content_hash"] = _adr_hash(adr)
        state["adrs"][adr_id] = adr
        state["next_adr"] = number + 1
        _save(name, state)
        return _public_adr(adr)


def adr_update(
    adr_id: str,
    *,
    title: object = _UNSET,
    context: object = _UNSET,
    drivers: object = _UNSET,
    options: object = _UNSET,
    outcome: object = _UNSET,
    consequences: object = _UNSET,
    assumptions: object = _UNSET,
    revisit_triggers: object = _UNSET,
    confirmation: object = _UNSET,
    affects: object = _UNSET,
    reversibility: object = _UNSET,
    blast_radius: object = _UNSET,
    sources: object = _UNSET,
    links: object = _UNSET,
    scope: object = _UNSET,
    domain: object = _UNSET,
    plan: str = "default",
) -> dict[str, Any]:
    """Edit a draft or proposed ADR; content edits invalidate attestation."""
    name = _plan_name(plan)
    fields = {
        "title": title,
        "context": context,
        "drivers": drivers,
        "options": options,
        "outcome": outcome,
        "consequences": consequences,
        "assumptions": assumptions,
        "revisit_triggers": revisit_triggers,
        "confirmation": confirmation,
        "affects": affects,
        "reversibility": reversibility,
        "blast_radius": blast_radius,
        "sources": sources,
        "links": links,
        "scope": scope,
        "domain": domain,
    }
    if all(value is _UNSET for value in fields.values()):
        raise ValueError("adr_update needs at least one field to change")
    with _plan_lock(name):
        state = _load(name)
        _require_draft(state)
        adr = _adr(state, adr_id)
        if adr.get("status") not in ("draft", "proposed"):
            raise ValueError(
                f"{adr_id} is {adr.get('status')}; accepted ADRs are immutable, add a superseding ADR"
            )
        if title is not _UNSET:
            adr["title"] = _text(title, "title")
        if context is not _UNSET:
            adr["context"] = _text(context, "context")
        if drivers is not _UNSET:
            drivers_text = _str_list(drivers, "drivers")
            if not drivers_text:
                raise ValueError("drivers must name at least one decision driver")
            adr["drivers"] = drivers_text
        if options is not _UNSET:
            adr["options"] = _normalize_options(options)
        if outcome is not _UNSET:
            adr["outcome"] = _normalize_outcome(outcome)
        if consequences is not _UNSET:
            adr["consequences"] = _normalize_consequences(consequences)
        if assumptions is not _UNSET:
            adr["assumptions"] = _normalize_assumptions(assumptions)
        if revisit_triggers is not _UNSET:
            adr["revisit_triggers"] = _str_list(revisit_triggers, "revisit_triggers")
        if confirmation is not _UNSET:
            adr["confirmation"] = _normalize_confirmation(confirmation)
        if affects is not _UNSET:
            adr["affects"] = _normalize_affects(affects)
        if reversibility is not _UNSET:
            if reversibility not in ("two-way-door", "one-way-door", "unknown"):
                raise ValueError(
                    "reversibility must be two-way-door, one-way-door or unknown"
                )
            adr["reversibility"] = reversibility
        if blast_radius is not _UNSET:
            if blast_radius not in ("component", "team", "cross-team", "org"):
                raise ValueError(
                    "blast_radius must be component, team, cross-team or org"
                )
            adr["blast_radius"] = blast_radius
        if sources is not _UNSET:
            adr["sources"] = _normalize_sources(sources)
        if links is not _UNSET:
            normalized = _normalize_links(links)
            _check_adr_links(state, adr_id, normalized)
            adr["links"] = normalized
        if scope is not _UNSET:
            adr["scope"] = _text(scope, "scope")
        if domain is not _UNSET:
            adr["domain"] = str(domain).strip()
        adr["attestation"] = None
        adr["user_decision"] = None
        adr["status"] = "draft"
        adr["content_hash"] = _adr_hash(adr)
        _save(name, state)
        return _public_adr(adr)


def adr_show(adr_id: str, plan: str = "default") -> dict[str, Any]:
    """Return one ADR with its current content hash and attestation state."""
    name = _plan_name(plan)
    state = _load(name)
    return _public_adr(_adr(state, adr_id))


def _affects_path(adr: dict[str, Any], paths: list[str]) -> bool:
    for matcher in adr.get("affects", []):
        if not isinstance(matcher, dict):
            continue
        pattern = str(matcher.get("pattern", ""))
        if not pattern:
            continue
        for path in paths:
            if fnmatch.fnmatch(path, pattern) or path.startswith(pattern.rstrip("/*")):
                return True
    return False


def adr_query(
    query: object = "",
    paths: list[str] | None = None,
    statuses: list[str] | None = None,
    plan: str = "default",
) -> dict[str, Any]:
    """Search ADRs; include rejected and superseded records as decision memory."""
    name = _plan_name(plan)
    state = _load(name)
    allowed = (
        set(_str_list(statuses, "statuses")) if bool(statuses) else set(ADR_STATUSES)
    )
    path_list = _str_list(paths, "paths")
    needle = query.strip().lower() if isinstance(query, str) else ""
    found: list[dict[str, Any]] = []
    for _adr_id, adr in sorted(state.get("adrs", {}).items()):
        if not isinstance(adr, dict) or adr.get("status") not in allowed:
            continue
        if path_list and not _affects_path(adr, path_list):
            continue
        if needle:
            haystack = " ".join(
                [
                    str(adr.get("title", "")),
                    str(adr.get("context", "")),
                    " ".join(str(item) for item in adr.get("drivers", [])),
                    " ".join(
                        str(option.get("name", ""))
                        for option in adr.get("options", [])
                        if isinstance(option, dict)
                    ),
                ]
            ).lower()
            if needle not in haystack:
                continue
        found.append(_public_adr(adr))
    return {"plan": name, "count": len(found), "adrs": found}


def adr_record_attestation(
    adr_id: str,
    base_hash: str,
    reviewer_session: str,
    findings: list[Any],
    ranking: list[str],
    rubric_scores: dict[str, Any],
    plan: str = "default",
) -> dict[str, Any]:
    """Record a fresh-context review bound to the ADR's current content hash."""
    name = _plan_name(plan)
    if not isinstance(findings, list):
        raise ValueError("findings must be a list")
    if not isinstance(rubric_scores, dict):
        raise ValueError("rubric_scores must be an object with D1..D8")
    scores: dict[str, float] = {}
    for key in RUBRIC_KEYS:
        value = rubric_scores.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"rubric_scores.{key} must be a number 0..4")
        if not 0 <= float(value) <= 4:
            raise ValueError(f"rubric_scores.{key} must be between 0 and 4")
        scores[key] = float(value)
    with _plan_lock(name):
        state = _load(name)
        _require_draft(state)
        adr = _adr(state, adr_id)
        current = _adr_hash(adr)
        if base_hash != current:
            raise ValueError(
                f"{adr_id} content hash is {current}, not {base_hash}; re-run review on the current ADR"
            )
        adr["attestation"] = {
            "base_hash": current,
            "reviewer_session": _text(reviewer_session, "reviewer_session"),
            "findings": copy.deepcopy(findings),
            "ranking": _str_list(ranking, "ranking"),
            "rubric_scores": scores,
            "recorded_at": time.time(),
        }
        if adr.get("status") == "draft":
            adr["status"] = "proposed"
        _save(name, state)
        return _public_adr(adr)


def adr_record_user_decision(
    adr_id: str,
    chosen_option: str,
    decided_by: str,
    answer_ref: str,
    rationale: object = "",
    plan: str = "default",
) -> dict[str, Any]:
    """Record the owner's decision for an attested ADR; the owner selects."""
    name = _plan_name(plan)
    chosen = _text(chosen_option, "chosen_option")
    rationale_text = rationale.strip() if isinstance(rationale, str) else ""
    with _plan_lock(name):
        state = _load(name)
        _require_draft(state)
        adr = _adr(state, adr_id)
        if adr.get("status") not in ("draft", "proposed"):
            raise ValueError(
                f"{adr_id} is {adr.get('status')}; it cannot be decided again"
            )
        attestation = adr.get("attestation")
        current = _adr_hash(adr)
        if not isinstance(attestation, dict):
            raise ValueError(
                f"{adr_id} needs a fresh attestation before the user decides"
            )
        if attestation.get("base_hash") != current:
            raise ValueError(
                f"{adr_id} attestation is stale; review the current content hash"
            )
        option_names = [
            str(option.get("name"))
            for option in adr.get("options", [])
            if isinstance(option, dict) and option.get("name")
        ]
        if chosen not in option_names:
            raise ValueError(
                f"{chosen!r} is not one of the ADR options: {', '.join(option_names)}"
            )
        recommendation = str(adr.get("outcome", {}).get("chosen_option", ""))
        if chosen != recommendation and not rationale_text:
            raise ValueError(
                "the user chose a different option than recommended; rationale is required"
            )
        adr["user_decision"] = {
            "chosen_option": chosen,
            "decided_by": _text(decided_by, "decided_by"),
            "answer_ref": _text(answer_ref, "answer_ref"),
            "rationale": rationale_text,
            "decided_at": time.time(),
        }
        adr["status"] = "accepted"
        _save(name, state)
        return _public_adr(adr)


def _scope_list(value: object, what: str = "scope") -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{what} must be a list of paths")
    out: list[str] = []
    for raw in value:
        path = _text(raw, f"{what} entry").replace("\\", "/")
        if path.startswith("/") or any(part == ".." for part in path.split("/")):
            raise ValueError(
                f"{what} path {path!r} must be relative and stay in the workspace"
            )
        while path.startswith("./"):
            path = path[2:]
        path = path.rstrip("/")
        if not path or path == ".":
            raise ValueError(f"{what} path {path!r} is empty")
        if path not in out:
            out.append(path)
    return out


def _dict_list(value: object, what: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{what} must be a list of objects")
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(value, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"{what} {index} must be an object")
        out.append(copy.deepcopy(raw))
    return out


def _normalize_evidence(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("evidence must be a list of evidence objects")
    allowed = {
        "id",
        "kind",
        "statement",
        "description",
        "command",
        "expect_exit",
        "timeout_s",
        "artifact",
        "metric",
        "threshold",
        "source",
        "accessed_at",
    }
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(value, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"evidence {index} must be an object")
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(
                f"evidence {index} has unknown keys: " + ", ".join(sorted(unknown))
            )
        kind = raw.get("kind", "command")
        if kind not in EVIDENCE_KINDS:
            raise ValueError(
                f"evidence {index}: kind must be one of {', '.join(EVIDENCE_KINDS)}"
            )
        statement = raw.get("statement", raw.get("description", ""))
        if not isinstance(statement, str) or not statement.strip():
            if kind in ("command", "test") and isinstance(raw.get("command"), str):
                statement = raw["command"]
            else:
                raise ValueError(f"evidence {index}: statement must be non-empty")
        entry: dict[str, Any] = {
            "id": f"e{index}",
            "kind": kind,
            "statement": statement.strip(),
        }
        if kind in ("command", "test"):
            command = raw.get("command")
            if not isinstance(command, str) or not command.strip():
                raise ValueError(f"evidence {index}: {kind} needs a command")
            entry["command"] = command.strip()
            expect_exit = raw.get("expect_exit", 0)
            if (
                isinstance(expect_exit, bool)
                or not isinstance(expect_exit, int)
                or not 0 <= expect_exit <= 255
            ):
                raise ValueError(f"evidence {index}: expect_exit must be 0..255")
            timeout_s = raw.get("timeout_s", 60.0)
            if (
                isinstance(timeout_s, bool)
                or not isinstance(timeout_s, (int, float))
                or not 0 < float(timeout_s) <= MAX_EVIDENCE_TIMEOUT
            ):
                raise ValueError(
                    f"evidence {index}: timeout_s must be > 0 and <= {MAX_EVIDENCE_TIMEOUT:g}"
                )
            entry["expect_exit"] = expect_exit
            entry["timeout_s"] = float(timeout_s)
        elif kind == "metric":
            metric = raw.get("metric")
            if not isinstance(metric, str) or not metric.strip():
                raise ValueError(f"evidence {index}: metric evidence needs a metric")
            entry["metric"] = metric.strip()
            if raw.get("threshold") is not None:
                entry["threshold"] = raw["threshold"]
        elif kind == "citation":
            source = raw.get("source")
            if not isinstance(source, str) or not source.strip():
                raise ValueError(f"evidence {index}: citation evidence needs a source")
            entry["source"] = source.strip()
            if raw.get("accessed_at") is not None:
                entry["accessed_at"] = _text(
                    raw.get("accessed_at"), f"evidence {index}.accessed_at"
                )
        elif kind == "artifact":
            artifact = raw.get("artifact")
            if not isinstance(artifact, str) or not artifact.strip():
                raise ValueError(
                    f"evidence {index}: artifact evidence needs an artifact path"
                )
            entry["artifact"] = artifact.strip()
        out.append(entry)
    return out


def _evidence_from_args(evidence: object, checks: object) -> list[dict[str, Any]]:
    if evidence is not None and checks not in (None, []):
        raise ValueError("pass evidence or checks, not both")
    if checks is not None:
        if not isinstance(checks, list):
            raise ValueError("checks must be a list of check objects")
        converted: list[dict[str, Any]] = []
        for raw in checks:
            if not isinstance(raw, dict):
                raise ValueError("checks entries must be objects")
            item = dict(raw)
            item.setdefault(
                "statement", item.get("description") or item.get("command", "")
            )
            item.setdefault("timeout_s", 60.0)
            converted.append(item)
        return _normalize_evidence(converted)
    return _normalize_evidence(evidence)


def _normalize_limits(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("limits must be an object")
    return copy.deepcopy(value)


def _normalize_environment(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        text = value.strip()
        return {"profile": text} if text else {}
    if not isinstance(value, dict):
        raise ValueError("environment must be an object or profile string")
    return copy.deepcopy(value)


def _normalize_scenarios(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("scenarios must be a list")
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(value, start=1):
        if isinstance(raw, str):
            out.append({"name": _text(raw, f"scenario {index}")})
            continue
        if not isinstance(raw, dict):
            raise ValueError(f"scenario {index} must be a string or object")
        unknown = set(raw) - set(SCENARIO_KEYS)
        if unknown:
            raise ValueError(
                f"scenario {index} has unknown keys: " + ", ".join(sorted(unknown))
            )
        name = _text(raw.get("name"), f"scenario {index}.name")
        scenario: dict[str, Any] = {"name": name}
        seed = raw.get("seed")
        if seed is not None:
            if isinstance(seed, bool) or not isinstance(seed, (int, str)):
                raise ValueError(f"scenario {index}.seed must be an int or string")
            if isinstance(seed, str):
                seed = _text(seed, f"scenario {index}.seed")
            scenario["seed"] = seed
        for key in ("setup", "teardown"):
            if raw.get(key) is not None:
                scenario[key] = _text(raw.get(key), f"scenario {index}.{key}")
        screenshots = raw.get("screenshots")
        if screenshots is not None:
            scenario["screenshots"] = _str_list(
                screenshots, f"scenario {index}.screenshots"
            )
        steps = raw.get("steps")
        if steps is not None:
            if not isinstance(steps, list):
                raise ValueError(f"scenario {index}.steps must be a list")
            normalized_steps: list[dict[str, Any]] = []
            for step_index, raw_step in enumerate(steps, start=1):
                item = (
                    {"tool": _text(raw_step, f"scenario {index}.step {step_index}")}
                    if isinstance(raw_step, str)
                    else raw_step
                )
                if not isinstance(item, dict):
                    raise ValueError(
                        f"scenario {index}.step {step_index} must be a string or object"
                    )
                unknown_step = set(item) - set(STEP_KEYS)
                if unknown_step:
                    raise ValueError(
                        f"scenario {index}.step {step_index} has unknown keys: "
                        + ", ".join(sorted(unknown_step))
                    )
                entry: dict[str, Any] = {
                    "tool": _text(
                        item.get("tool"), f"scenario {index}.step {step_index}.tool"
                    )
                }
                if item.get("args") is not None:
                    if not isinstance(item["args"], dict):
                        raise ValueError(
                            f"scenario {index}.step {step_index}.args must be an object"
                        )
                    entry["args"] = copy.deepcopy(item["args"])
                if item.get("expect") is not None:
                    entry["expect"] = _text(
                        item.get("expect"),
                        f"scenario {index}.step {step_index}.expect",
                    )
                if item.get("screenshot") is not None:
                    entry["screenshot"] = _text(
                        item.get("screenshot"),
                        f"scenario {index}.step {step_index}.screenshot",
                    )
                normalized_steps.append(entry)
            scenario["steps"] = normalized_steps
        out.append(scenario)
    return out


def _normalize_git(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("git must be an object")
    return copy.deepcopy(value)


def _depends_refs(
    state: dict[str, Any],
    item_id: str,
    parent: str | None,
    value: object,
    *,
    ignore_existing_id: bool = False,
) -> list[str]:
    refs = _str_list(value, "depends_on")
    for dep in refs:
        if dep == item_id:
            raise ValueError(f"task {item_id} cannot depend on itself")
        if dep not in state["items"]:
            raise ValueError(f"unknown dependency {dep!r}")
        target = state["items"][dep]
        target_parent = target.get("parent")
        if parent is None:
            if target_parent is not None:
                raise ValueError(
                    f"top-level task {item_id} cannot depend on subtask {dep}; depend on its epic"
                )
        elif target_parent != parent:
            raise ValueError(
                f"subtask {item_id} may depend only on sibling subtasks of epic {parent}, not {dep}"
            )
    for dep in refs:
        if _would_cycle(state, item_id, refs, ignore_existing_id=ignore_existing_id):
            raise ValueError(f"dependency cycle: {item_id} -> {dep}")
    return refs


def _would_cycle(
    state: dict[str, Any],
    item_id: str,
    refs: list[str],
    *,
    ignore_existing_id: bool = False,
) -> bool:
    del ignore_existing_id
    seen: set[str] = set()

    def visit(node: str) -> bool:
        if node == item_id:
            return True
        if node in seen:
            return False
        seen.add(node)
        current = state["items"].get(node)
        if not isinstance(current, dict):
            return False
        return any(visit(str(nxt)) for nxt in current.get("depends_on", []))

    return any(visit(ref) for ref in refs)


def _parent_ref(
    state: dict[str, Any], item_kind: str, value: object, item_id: str | None = None
) -> str | None:
    if value is None or value == "":
        if item_kind == "epic":
            return None
        return None
    parent = _text(value, "parent")
    if item_kind == "epic":
        raise ValueError("an epic cannot have a parent")
    if parent == item_id:
        raise ValueError("a task cannot be its own parent")
    if parent not in state["items"]:
        raise ValueError(f"unknown parent epic {parent!r}")
    parent_item = state["items"][parent]
    if parent_item.get("kind") != "epic":
        raise ValueError(f"parent {parent} is {parent_item.get('kind')}, not an epic")
    return parent


def _canonical_kind(value: object) -> str:
    text = _text(value, "kind")
    if text not in PLAN_KINDS:
        raise ValueError(
            "kind must be one of " + ", ".join(PLAN_KINDS) + f" (got {text!r})"
        )
    return text


def _item_size(kind: str, value: object) -> str:
    if value is None or value == "":
        return "M" if kind == "epic" else "S"
    size = _text(value, "size")
    if kind == "epic":
        if size not in EPIC_SIZES:
            raise ValueError("epic size must be M, L or XL")
        return size
    if size != "S":
        raise ValueError(
            "a workable leaf task must be size S; split bigger work into an epic"
        )
    return size


def _ready_info(state: dict[str, Any], item_id: str) -> tuple[bool, list[str]]:
    item = _item(state, item_id)
    if item.get("status") != "open":
        return False, []
    if item.get("kind") == "epic":
        return False, []
    blocked: list[str] = []
    for dep in item.get("depends_on", []):
        dep_item = state["items"].get(str(dep))
        if not isinstance(dep_item, dict) or dep_item.get("status") != "done":
            blocked.append(str(dep))
    parent_id = item.get("parent")
    if isinstance(parent_id, str) and parent_id in state["items"]:
        epic = state["items"][parent_id]
        for dep in epic.get("depends_on", []):
            dep_item = state["items"].get(str(dep))
            if (
                not isinstance(dep_item, dict) or dep_item.get("status") != "done"
            ) and str(dep) not in blocked:
                blocked.append(str(dep))
    return len(blocked) == 0, blocked


def _public_item(
    state: dict[str, Any], item_id: str, item: dict[str, Any]
) -> dict[str, Any]:
    ready, blocked_by = (
        _ready_info(state, item_id) if item_id in state["items"] else (False, [])
    )
    public = copy.deepcopy(item)
    public["id"] = item_id
    public["ready"] = ready
    public["blocked_by"] = blocked_by
    public["active"] = item.get("status") == "active"
    public["adr_hashes"] = {
        adr_id: _adr_hash(state["adrs"][adr_id])
        for adr_id in item.get("adr_refs", [])
        if adr_id in state.get("adrs", {})
    }
    return public


def _new_task(
    state: dict[str, Any],
    *,
    title: str,
    kind: str,
    description: object,
    scope: object,
    deliverable: object,
    evidence: list[dict[str, Any]],
    adr_refs: object,
    parent: object,
    depends_on: object,
    size: object,
    skills: object,
    tools: object,
    environment: object,
    exclusive_keys: object,
    resources: object,
    limits: object,
    git: object,
    criteria: object,
    scenarios: object,
    thresholds: object,
    open_questions: object,
) -> tuple[str, dict[str, Any]]:
    number = int(state.get("next_id", 1))
    task_id = f"t{number}"
    while task_id in state["items"]:
        number += 1
        task_id = f"t{number}"
    kind_text = _canonical_kind(kind)
    parent_id = _parent_ref(state, kind_text, parent)
    deps = _depends_refs(state, task_id, parent_id, depends_on)
    refs = _str_list(adr_refs, "adr_refs")
    for ref in refs:
        if ref not in state["adrs"]:
            raise ValueError(f"unknown ADR reference {ref!r}")
    item: dict[str, Any] = {
        "title": _text(title, "title"),
        "kind": kind_text,
        "description": description.strip() if isinstance(description, str) else "",
        "skills": _str_list(skills, "skills"),
        "depends_on": deps,
        "status": "open",
        "revision": 1,
        "frozen": False,
        "checks": [],
        "results": {},
        "judgement": None,
        "validated_by": None,
        "blocked_reason": None,
        "parent": parent_id,
        "size": _item_size(kind_text, size),
        "scope": _scope_list(scope),
        "deliverable": deliverable.strip() if isinstance(deliverable, str) else "",
        "evidence": evidence,
        "adr_refs": refs,
        "tools": _str_list(tools, "tools"),
        "environment": _normalize_environment(environment),
        "exclusive_keys": _str_list(exclusive_keys, "exclusive_keys"),
        "resources": _str_list(resources, "resources"),
        "limits": _normalize_limits(limits),
        "git": _normalize_git(git),
        "criteria": _str_list(criteria, "criteria"),
        "scenarios": _normalize_scenarios(scenarios),
        "thresholds": copy.deepcopy(thresholds) if isinstance(thresholds, dict) else {},
        "open_questions": _str_list(open_questions, "open_questions"),
        "evidence_records": [],
        "claims": [],
        "current_claim": None,
        "user_review": None,
        "reopenings": [],
        "completed_sha": None,
    }
    return task_id, item


def add_task(
    title: str,
    kind: str,
    description: str = "",
    scope: list[str] | None = None,
    deliverable: str = "",
    evidence: list[dict[str, Any]] | None = None,
    checks: list[dict[str, Any]] | None = None,
    adr_refs: list[str] | None = None,
    parent: str | None = None,
    depends_on: list[str] | None = None,
    size: str | None = None,
    skills: list[str] | None = None,
    tools: list[str] | None = None,
    environment: dict[str, Any] | str | None = None,
    exclusive_keys: list[str] | None = None,
    resources: list[str] | None = None,
    limits: dict[str, Any] | None = None,
    git: dict[str, Any] | None = None,
    criteria: list[str] | None = None,
    scenarios: list[Any] | None = None,
    thresholds: dict[str, Any] | None = None,
    open_questions: list[str] | None = None,
    plan: str = "default",
) -> dict[str, Any]:
    """Add a draft task or epic; epic dependencies may target other epics/tasks."""
    name = _plan_name(plan)
    normalized_evidence = _evidence_from_args(evidence, checks)
    with _plan_lock(name):
        state = _load(name)
        _require_draft(state)
        task_id, item = _new_task(
            state,
            title=title,
            kind=kind,
            description=description,
            scope=scope,
            deliverable=deliverable,
            evidence=normalized_evidence,
            adr_refs=adr_refs,
            parent=parent,
            depends_on=depends_on,
            size=size,
            skills=skills,
            tools=tools,
            environment=environment,
            exclusive_keys=exclusive_keys,
            resources=resources,
            limits=limits,
            git=git,
            criteria=criteria,
            scenarios=scenarios,
            thresholds=thresholds,
            open_questions=open_questions,
        )
        state["items"][task_id] = item
        state["next_id"] = int(task_id[1:]) + 1
        _save(name, state)
        return _public_item(state, task_id, item)


def update_task(
    task_id: str,
    *,
    title: object = _UNSET,
    kind: object = _UNSET,
    description: object = _UNSET,
    scope: object = _UNSET,
    deliverable: object = _UNSET,
    evidence: object = _UNSET,
    checks: object = _UNSET,
    adr_refs: object = _UNSET,
    parent: object = _UNSET,
    depends_on: object = _UNSET,
    size: object = _UNSET,
    skills: object = _UNSET,
    tools: object = _UNSET,
    environment: object = _UNSET,
    exclusive_keys: object = _UNSET,
    resources: object = _UNSET,
    limits: object = _UNSET,
    git: object = _UNSET,
    criteria: object = _UNSET,
    scenarios: object = _UNSET,
    thresholds: object = _UNSET,
    open_questions: object = _UNSET,
    plan: str = "default",
) -> dict[str, Any]:
    """Edit a draft task before the plan is accepted or the task is claimed."""
    name = _plan_name(plan)
    fields = {
        "title": title,
        "kind": kind,
        "description": description,
        "scope": scope,
        "deliverable": deliverable,
        "evidence": evidence,
        "checks": checks,
        "adr_refs": adr_refs,
        "parent": parent,
        "depends_on": depends_on,
        "size": size,
        "skills": skills,
        "tools": tools,
        "environment": environment,
        "exclusive_keys": exclusive_keys,
        "resources": resources,
        "limits": limits,
        "git": git,
        "criteria": criteria,
        "scenarios": scenarios,
        "thresholds": thresholds,
        "open_questions": open_questions,
    }
    if all(value is _UNSET for value in fields.values()):
        raise ValueError("update_task needs at least one field to change")
    with _plan_lock(name):
        state = _load(name)
        _require_draft(state)
        item = _item(state, task_id)
        if item.get("status") in ("done", "cancelled"):
            raise ValueError(f"{task_id} is {item.get('status')} and cannot be updated")
        if item.get("status") == "active" or item.get("current_claim"):
            raise ValueError(
                f"{task_id} is claimed; only an unclaimed draft task can change"
            )
        new_kind = (
            _canonical_kind(kind) if kind is not _UNSET else str(item.get("kind"))
        )
        new_parent = (
            _parent_ref(state, new_kind, parent, task_id)
            if parent is not _UNSET
            else item.get("parent")
        )
        if kind is not _UNSET and new_kind == "epic" and new_parent is not None:
            raise ValueError("an epic cannot have a parent")
        if kind is not _UNSET and new_kind != "epic" and item.get("parent") is not None:
            new_parent = item.get("parent")
        if parent is not _UNSET and new_parent is None and new_kind != "epic":
            pass
        if title is not _UNSET:
            item["title"] = _text(title, "title")
        if kind is not _UNSET:
            item["kind"] = new_kind
        if parent is not _UNSET or kind is not _UNSET:
            item["parent"] = new_parent
        if description is not _UNSET:
            item["description"] = (
                description.strip() if isinstance(description, str) else ""
            )
        if scope is not _UNSET:
            item["scope"] = _scope_list(scope)
        if deliverable is not _UNSET:
            item["deliverable"] = (
                deliverable.strip() if isinstance(deliverable, str) else ""
            )
        if evidence is not _UNSET or checks is not _UNSET:
            item["evidence"] = _evidence_from_args(
                None if evidence is _UNSET else evidence,
                None if checks is _UNSET else checks,
            )
        if adr_refs is not _UNSET:
            refs = _str_list(adr_refs, "adr_refs")
            for ref in refs:
                if ref not in state["adrs"]:
                    raise ValueError(f"unknown ADR reference {ref!r}")
            item["adr_refs"] = refs
        if depends_on is not _UNSET:
            item["depends_on"] = _depends_refs(
                state, task_id, new_parent, depends_on, ignore_existing_id=True
            )
        elif parent is not _UNSET:
            item["depends_on"] = _depends_refs(
                state, task_id, new_parent, item.get("depends_on", [])
            )
        if size is not _UNSET:
            item["size"] = _item_size(new_kind, size)
        elif kind is not _UNSET:
            item["size"] = _item_size(new_kind, None)
        if skills is not _UNSET:
            item["skills"] = _str_list(skills, "skills")
        if tools is not _UNSET:
            item["tools"] = _str_list(tools, "tools")
        if environment is not _UNSET:
            item["environment"] = _normalize_environment(environment)
        if exclusive_keys is not _UNSET:
            item["exclusive_keys"] = _str_list(exclusive_keys, "exclusive_keys")
        if resources is not _UNSET:
            item["resources"] = _str_list(resources, "resources")
        if limits is not _UNSET:
            item["limits"] = _normalize_limits(limits)
        if git is not _UNSET:
            item["git"] = _normalize_git(git)
        if criteria is not _UNSET:
            item["criteria"] = _str_list(criteria, "criteria")
        if scenarios is not _UNSET:
            item["scenarios"] = _normalize_scenarios(scenarios)
        if thresholds is not _UNSET:
            item["thresholds"] = (
                copy.deepcopy(thresholds) if isinstance(thresholds, dict) else {}
            )
        if open_questions is not _UNSET:
            item["open_questions"] = _str_list(open_questions, "open_questions")
        item["revision"] = int(item.get("revision", 1)) + 1
        item["evidence_records"] = []
        _save(name, state)
        return _public_item(state, task_id, item)


class _Diagnostics:
    def __init__(self) -> None:
        self.errors: list[dict[str, Any]] = []
        self.warnings: list[dict[str, Any]] = []

    def error(self, code: str, path: str, message: str) -> None:
        self.errors.append({"code": code, "path": path, "message": message})

    def warn(self, code: str, path: str, message: str) -> None:
        self.warnings.append({"code": code, "path": path, "message": message})


def _validate_adr(
    state: dict[str, Any], adr_id: str, adr: dict[str, Any], diag: _Diagnostics
) -> None:
    base = f"adrs.{adr_id}"
    for field in ("title", "context"):
        if not isinstance(adr.get(field), str) or not adr[field].strip():
            diag.error(
                "adr-field-missing", f"{base}.{field}", f"{field} must be non-empty"
            )
    drivers = adr.get("drivers")
    if not isinstance(drivers, list) or not drivers:
        diag.error(
            "adr-drivers-missing",
            f"{base}.drivers",
            "ADR needs at least one decision driver",
        )
    options = adr.get("options")
    if not isinstance(options, list) or len(options) < 2:
        diag.error(
            "adr-options-too-few",
            f"{base}.options",
            "ADR needs at least two credible options",
        )
        option_names: list[str] = []
    else:
        option_names = [
            str(opt.get("name", "")).strip()
            for opt in options
            if isinstance(opt, dict) and str(opt.get("name", "")).strip()
        ]
        if len(option_names) < 2:
            diag.error(
                "adr-options-invalid", f"{base}.options", "each option needs a name"
            )
    outcome = _as_dict(adr.get("outcome"))
    if not str(outcome.get("justification", "")).strip():
        diag.error(
            "adr-justification-missing",
            f"{base}.outcome",
            "outcome needs justification",
        )
    consequence = _as_dict(adr.get("consequences"))
    if not _str_list(consequence.get("good"), "good"):
        diag.error(
            "adr-good-consequence-missing",
            f"{base}.consequences",
            "name good consequences",
        )
    if not _str_list(consequence.get("bad"), "bad"):
        diag.error(
            "adr-no-negative-consequence",
            f"{base}.consequences",
            "name at least one negative consequence",
        )
    confirmation = adr.get("confirmation")
    if not isinstance(confirmation, list) or not confirmation:
        diag.error(
            "adr-confirmation-missing",
            f"{base}.confirmation",
            "name how the decision is confirmed",
        )
    triggers = adr.get("revisit_triggers")
    if not isinstance(triggers, list) or not triggers:
        diag.error(
            "adr-revisit-trigger-missing",
            f"{base}.revisit_triggers",
            "name a revisit trigger",
        )
    for index, assumption in enumerate(adr.get("assumptions", []) or []):
        if not isinstance(assumption, dict):
            diag.error(
                "adr-assumption-invalid",
                f"{base}.assumptions[{index}]",
                "assumption must be an object",
            )
            continue
        if assumption.get("accepted_risk") is not True and not assumption.get(
            "verification"
        ):
            diag.error(
                "adr-assumption-unowned",
                f"{base}.assumptions[{index}]",
                "assumption needs verification or accepted_risk=true",
            )
    sources = adr.get("sources")
    if not isinstance(sources, list) or not sources:
        diag.error(
            "adr-sources-missing",
            f"{base}.sources",
            "cite at least one source with identifier",
        )
    else:
        for index, source in enumerate(sources):
            if not isinstance(source, dict) or not source.get("identifier"):
                diag.error(
                    "adr-source-invalid",
                    f"{base}.sources[{index}]",
                    "source needs an identifier",
                )
            elif not source.get("accessed_at"):
                diag.error(
                    "adr-source-accessed-missing",
                    f"{base}.sources[{index}].accessed_at",
                    "source needs the accessed_at timestamp from the tool",
                )
    for key, targets in (adr.get("links") or {}).items():
        if not isinstance(targets, list):
            diag.error(
                "adr-links-invalid", f"{base}.links.{key}", "links must be lists"
            )
            continue
        for target in targets:
            if target not in state.get("adrs", {}):
                diag.error(
                    "adr-link-missing", f"{base}.links.{key}", f"unknown ADR {target!r}"
                )
            if key == "supersedes" and target in state.get("adrs", {}):
                old = state["adrs"][target]
                successor = (old.get("links") or {}).get("superseded_by", [])
                if successor and adr_id not in successor:
                    diag.error(
                        "adr-supersession-inconsistent",
                        f"{base}.links.supersedes",
                        f"{target} names a different successor",
                    )
    if adr.get("status") != "accepted":
        diag.error(
            "adr-unresolved",
            f"{base}.status",
            f"ADR is {adr.get('status')}; it needs a user decision and accepted status",
        )
    user_decision = adr.get("user_decision")
    if not isinstance(user_decision, dict):
        diag.error(
            "adr-user-decision-missing",
            f"{base}.user_decision",
            "the user must select an option",
        )
    else:
        chosen = str(user_decision.get("chosen_option", ""))
        if chosen not in option_names:
            diag.error(
                "adr-chosen-invalid",
                f"{base}.user_decision.chosen_option",
                "chosen option is not in options",
            )
        if not user_decision.get("decided_by") or not user_decision.get("answer_ref"):
            diag.error(
                "adr-decision-provenance-missing",
                f"{base}.user_decision",
                "decided_by and answer_ref are required",
            )
        recommended = str(outcome.get("chosen_option", ""))
        if (
            chosen != recommended
            and not str(user_decision.get("rationale", "")).strip()
        ):
            diag.error(
                "adr-override-rationale-missing",
                f"{base}.user_decision",
                "record why the user overrode the recommendation",
            )
    attestation = adr.get("attestation")
    current = _adr_hash(adr)
    if not isinstance(attestation, dict):
        diag.error(
            "adr-attestation-missing",
            f"{base}.attestation",
            "fresh-context attestation is required",
        )
    else:
        if attestation.get("base_hash") != current:
            diag.error(
                "adr-attestation-stale",
                f"{base}.attestation",
                "attestation was made for older content",
            )
        if not attestation.get("reviewer_session"):
            diag.error(
                "adr-attestation-session-missing",
                f"{base}.attestation",
                "reviewer_session is required",
            )
        ranking = attestation.get("ranking")
        if not isinstance(ranking, list) or not ranking:
            diag.error(
                "adr-attestation-ranking-missing",
                f"{base}.attestation.ranking",
                "record a ranking",
            )
        scores = attestation.get("rubric_scores")
        if not isinstance(scores, dict):
            diag.error(
                "adr-rubric-missing",
                f"{base}.attestation.rubric_scores",
                "record D1..D8 scores",
            )
        else:
            for key in RUBRIC_KEYS:
                value = scores.get(key)
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not 0 <= float(value) <= 4
                ):
                    diag.error(
                        "adr-rubric-invalid",
                        f"{base}.attestation.rubric_scores.{key}",
                        "score must be 0..4",
                    )


def _validate_cycle(state: dict[str, Any], diag: _Diagnostics) -> None:
    items = state.get("items", {})
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(node: str, trail: list[str]) -> None:
        if node in done:
            return
        if node in visiting:
            cycle = " -> ".join([*trail, node])
            diag.error(
                "task-dependency-cycle",
                f"items.{node}.depends_on",
                f"dependency cycle: {cycle}",
            )
            return
        visiting.add(node)
        current = items.get(node)
        if isinstance(current, dict):
            for dep in current.get("depends_on", []) or []:
                visit(str(dep), [*trail, node])
        visiting.discard(node)
        done.add(node)

    for item_id in items:
        visit(str(item_id), [])


def _evidence_kinds(item: dict[str, Any]) -> set[str]:
    kinds: set[str] = set()
    for entry in item.get("evidence", []) or []:
        if isinstance(entry, dict):
            kinds.add(str(entry.get("kind", "")))
    return kinds


def _validate_verification(base: str, item: dict[str, Any], diag: _Diagnostics) -> None:
    environment = item.get("environment")
    if not isinstance(environment, dict) or not environment:
        diag.error(
            "task-environment-missing",
            f"{base}.environment",
            "verification needs its structured launch environment",
        )
    else:
        launch = environment.get("launch")
        if not isinstance(launch, str) or not launch.strip():
            diag.error(
                "task-verification-launch-missing",
                f"{base}.environment.launch",
                "verification needs the command that launches the real application",
            )
        render = environment.get("render")
        if render not in OFFSCREEN_RENDER_MODES:
            if render == "foreground":
                reason = environment.get("display_reason")
                if not isinstance(reason, str) or not reason.strip():
                    diag.error(
                        "task-verification-foreground-reason-missing",
                        f"{base}.environment.display_reason",
                        "foreground rendering needs a reason; prefer offscreen/headless",
                    )
            else:
                diag.error(
                    "task-verification-render-invalid",
                    f"{base}.environment.render",
                    "render must be offscreen, headless, virtual-display or justified foreground",
                )
        isolation = environment.get("isolation")
        if not isinstance(isolation, dict) or any(
            not isinstance(isolation.get(key), str) or not isolation[key].strip()
            for key in ISOLATION_KEYS
        ):
            diag.error(
                "task-verification-isolation-missing",
                f"{base}.environment.isolation",
                "verification needs isolated home, state_dir and network declarations",
            )
        seed = environment.get("seed")
        if (
            isinstance(seed, bool)
            or not isinstance(seed, (int, str))
            or (isinstance(seed, str) and not seed.strip())
        ):
            diag.error(
                "task-verification-seed-missing",
                f"{base}.environment.seed",
                "verification needs a fixed seed for repeatable runs",
            )
        clock = environment.get("clock")
        if not isinstance(clock, str) or not clock.strip():
            diag.error(
                "task-verification-clock-missing",
                f"{base}.environment.clock",
                "verification needs a fixed clock/timezone/locale declaration",
            )
    tools = item.get("tools") or []
    mcp = environment.get("mcp") if isinstance(environment, dict) else None
    mcp_ok = (
        isinstance(mcp, dict)
        and isinstance(mcp.get("server"), str)
        and mcp["server"].strip()
    ) or any(str(tool).startswith("mcp:") for tool in tools)
    if not mcp_ok:
        diag.error(
            "task-verification-mcp-missing",
            f"{base}.tools",
            "verification needs MCP interaction tools (tools entry mcp:<server>/<tool> or environment.mcp.server)",
        )
    scenarios = item.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        diag.error(
            "task-verification-scenarios-missing",
            f"{base}.scenarios",
            "verification needs at least one structured scenario",
        )
        return
    for index, scenario in enumerate(scenarios):
        if not isinstance(scenario, dict) or not scenario.get("name"):
            diag.error(
                "task-verification-scenario-invalid",
                f"{base}.scenarios[{index}]",
                "scenario must be an object with a name",
            )
            continue
        steps = scenario.get("steps")
        if not isinstance(steps, list) or not steps:
            diag.error(
                "task-verification-scenario-steps-missing",
                f"{base}.scenarios[{index}].steps",
                "scenario needs MCP interaction steps",
            )
        else:
            screenshots = list(scenario.get("screenshots") or [])
            for step_index, step in enumerate(steps):
                if not isinstance(step, dict) or not step.get("tool"):
                    diag.error(
                        "task-verification-step-invalid",
                        f"{base}.scenarios[{index}].steps[{step_index}]",
                        "each step needs an MCP tool",
                    )
                    continue
                if not str(step.get("expect", "")).strip():
                    diag.error(
                        "task-verification-step-expect-missing",
                        f"{base}.scenarios[{index}].steps[{step_index}].expect",
                        "each interaction step needs an expected observation",
                    )
                if step.get("screenshot"):
                    screenshots.append(str(step["screenshot"]))
            if not screenshots:
                diag.error(
                    "task-verification-screenshots-missing",
                    f"{base}.scenarios[{index}].screenshots",
                    "scenario needs screenshot capture points",
                )


def _validate_task(
    state: dict[str, Any], task_id: str, item: dict[str, Any], diag: _Diagnostics
) -> None:
    base = f"items.{task_id}"
    kind = item.get("kind")
    if kind not in PLAN_KINDS:
        diag.error("task-kind-invalid", f"{base}.kind", f"unknown kind {kind!r}")
        return
    if not str(item.get("title", "")).strip():
        diag.error("task-title-missing", f"{base}.title", "title must be non-empty")
    if not str(item.get("description", "")).strip():
        diag.error(
            "task-description-missing",
            f"{base}.description",
            "description must be precise and non-empty",
        )
    if item.get("open_questions"):
        diag.error(
            "task-open-questions",
            f"{base}.open_questions",
            "a workable task may not have open questions",
        )
    parent = item.get("parent")
    if parent is not None:
        if parent not in state.get("items", {}):
            diag.error(
                "task-parent-missing",
                f"{base}.parent",
                f"unknown parent epic {parent!r}",
            )
        else:
            parent_item = state["items"][parent]
            if parent_item.get("kind") != "epic":
                diag.error(
                    "task-parent-not-epic",
                    f"{base}.parent",
                    f"parent {parent} is not an epic",
                )
            if kind == "epic":
                diag.error(
                    "epic-with-parent",
                    f"{base}.parent",
                    "an epic cannot be nested in another epic",
                )
    children = [
        child_id
        for child_id, child in state.get("items", {}).items()
        if isinstance(child, dict) and child.get("parent") == task_id
    ]
    size = item.get("size")
    if kind == "epic":
        if size not in EPIC_SIZES:
            diag.error(
                "epic-size-invalid", f"{base}.size", "epic size must be M, L or XL"
            )
        if len(children) < 2:
            diag.error(
                "epic-too-few-children",
                f"{base}.children",
                "an epic needs at least two S subtasks",
            )
        if not item.get("evidence"):
            diag.error(
                "epic-evidence-missing",
                f"{base}.evidence",
                "an epic needs integration evidence",
            )
        elif not _evidence_kinds(item) & {"command", "test", "artifact", "metric"}:
            diag.error(
                "task-epic-evidence-unverifiable",
                f"{base}.evidence",
                "epic integration evidence needs a command, test, metric or artifact",
            )
    else:
        if size != "S":
            diag.error(
                "leaf-size-invalid", f"{base}.size", "workable leaves must be size S"
            )
        if not str(item.get("deliverable", "")).strip():
            diag.error(
                "task-deliverable-missing",
                f"{base}.deliverable",
                "name the deliverable",
            )
        refs = item.get("adr_refs")
        if not isinstance(refs, list) or not refs:
            diag.error(
                "task-adr-ref-missing",
                f"{base}.adr_refs",
                "link the task to its ADR decisions",
            )
        else:
            for ref in refs:
                if ref not in state.get("adrs", {}):
                    diag.error(
                        "task-adr-ref-unknown",
                        f"{base}.adr_refs",
                        f"unknown ADR {ref!r}",
                    )
        evidence = item.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            diag.error(
                "task-evidence-missing",
                f"{base}.evidence",
                "name the evidence that proves the task",
            )
        else:
            for index, entry in enumerate(evidence):
                if not isinstance(entry, dict) or not entry.get("statement"):
                    diag.error(
                        "task-evidence-invalid",
                        f"{base}.evidence[{index}]",
                        "evidence needs a statement",
                    )
                    continue
                ekind = entry.get("kind")
                if ekind not in EVIDENCE_KINDS:
                    diag.error(
                        "task-evidence-kind-invalid",
                        f"{base}.evidence[{index}]",
                        f"unknown evidence kind {ekind!r}",
                    )
                if ekind in ("command", "test") and not entry.get("command"):
                    diag.error(
                        "task-evidence-command-missing",
                        f"{base}.evidence[{index}]",
                        "command evidence needs a command",
                    )
                if ekind == "citation":
                    if not entry.get("source"):
                        diag.error(
                            "task-evidence-source-missing",
                            f"{base}.evidence[{index}]",
                            "citation evidence needs a source",
                        )
                    if not entry.get("accessed_at"):
                        diag.error(
                            "task-citation-accessed-missing",
                            f"{base}.evidence[{index}]",
                            "citation evidence needs accessed_at",
                        )
                if ekind == "metric" and not entry.get("metric"):
                    diag.error(
                        "task-evidence-metric-missing",
                        f"{base}.evidence[{index}]",
                        "metric evidence needs a metric",
                    )
                if ekind == "artifact" and not entry.get("artifact"):
                    diag.error(
                        "task-evidence-artifact-missing",
                        f"{base}.evidence[{index}]",
                        "artifact evidence needs a path",
                    )
        kinds = _evidence_kinds(item)
        if kind == "verification":
            if not kinds & {"command", "test"}:
                diag.error(
                    "task-verification-run-missing",
                    f"{base}.evidence",
                    "verification needs a command or test that launches the real app",
                )
            if "artifact" not in kinds:
                diag.error(
                    "task-verification-artifact-evidence-missing",
                    f"{base}.evidence",
                    "verification needs screenshot/artifact evidence",
                )
            if "report" not in kinds:
                diag.error(
                    "task-verification-report-evidence-missing",
                    f"{base}.evidence",
                    "verification needs report evidence with the launched-app verdict",
                )
        elif kind in ("implementation", "benchmark", "profiling"):
            if not kinds & {"command", "test", "metric"}:
                diag.error(
                    "task-executable-evidence-missing",
                    f"{base}.evidence",
                    f"{kind} needs command, test or metric evidence",
                )
            elif kind == "implementation" and not kinds & {"command", "test"}:
                diag.error(
                    "task-implementation-evidence-missing",
                    f"{base}.evidence",
                    "implementation needs its own command or test evidence",
                )
        elif kind == "research":
            if not kinds & {"citation", "report", "artifact", "decision"}:
                diag.error(
                    "task-research-evidence-missing",
                    f"{base}.evidence",
                    "research needs citation/report evidence",
                )
        elif kind in ("observation", "explorer") and not kinds & {
            "report",
            "artifact",
            "decision",
        }:
            diag.error(
                "task-report-evidence-missing",
                f"{base}.evidence",
                "observation/explorer needs report evidence",
            )
        if kind == "implementation" and not item.get("scope"):
            diag.error(
                "task-scope-missing",
                f"{base}.scope",
                "implementation needs a write scope",
            )
        elif kind == "verification":
            _validate_verification(base, item, diag)
        elif kind == "profiling" and not item.get("scenarios"):
            diag.error(
                "task-scenarios-missing",
                f"{base}.scenarios",
                "profiling needs precise scenarios",
            )
        elif kind == "benchmark":
            if not item.get("criteria"):
                diag.error(
                    "task-criteria-missing",
                    f"{base}.criteria",
                    "benchmark needs comparison criteria",
                )
            if not item.get("scenarios"):
                diag.error(
                    "task-scenarios-missing",
                    f"{base}.scenarios",
                    "benchmark needs scenarios",
                )
            if "metric" not in kinds:
                diag.error(
                    "task-benchmark-metric-missing",
                    f"{base}.evidence",
                    "benchmark needs metric evidence",
                )
        if kind == "profiling" and "artifact" not in kinds:
            diag.error(
                "task-profiling-artifact-missing",
                f"{base}.evidence",
                "profiling needs a profile artifact",
            )
    for dep in item.get("depends_on", []) or []:
        if dep not in state.get("items", {}):
            diag.error(
                "task-dependency-missing",
                f"{base}.depends_on",
                f"unknown dependency {dep!r}",
            )
            continue
        target = state["items"][dep]
        if parent is None:
            if target.get("parent") is not None:
                diag.error(
                    "task-dep-subtask",
                    f"{base}.depends_on",
                    "top-level task cannot depend on a subtask",
                )
        elif target.get("parent") != parent:
            diag.error(
                "task-dep-cross-epic",
                f"{base}.depends_on",
                "subtask deps must stay in its epic",
            )
    _scope_list(item.get("scope"), f"{base}.scope")
    _scope_list(item.get("exclusive_keys") or [], f"{base}.exclusive_keys")


def _collect_diagnostics(state: dict[str, Any]) -> _Diagnostics:
    diag = _Diagnostics()
    meta = _as_dict(state.get("meta"))
    if not str(meta.get("goal", "")).strip():
        diag.error("plan-goal-missing", "meta.goal", "goal must be non-empty")
    if not meta.get("success_criteria"):
        diag.error(
            "plan-success-missing",
            "meta.success_criteria",
            "name at least one success criterion",
        )
    git = _as_dict(meta.get("git"))
    if git.get("integration") != "rebase":
        diag.error(
            "git-integration-not-rebase",
            "meta.git.integration",
            "git integration must be rebase",
        )
    if git.get("worktree_mode") not in ("per-task", "target-tree"):
        diag.error(
            "git-worktree-invalid",
            "meta.git.worktree_mode",
            "worktree_mode must be per-task or target-tree",
        )
    if not str(git.get("target_branch", "")).strip():
        diag.error(
            "git-target-branch-missing",
            "meta.git.target_branch",
            "target branch must be named",
        )
    if not str(git.get("commit_format", "")).strip():
        diag.error(
            "git-commit-format-missing",
            "meta.git.commit_format",
            "commit format must be named",
        )
    adrs = _as_dict(state.get("adrs"))
    if not adrs:
        diag.error(
            "plan-no-adr", "adrs", "an ADR decision record is required before work"
        )
    for adr_id, adr in sorted(adrs.items()):
        if isinstance(adr, dict):
            _validate_adr(state, str(adr_id), adr, diag)
        else:
            diag.error("adr-fold-invalid", f"adrs.{adr_id}", "ADR must be an object")
    items = _as_dict(state.get("items"))
    for task_id, item in sorted(items.items()):
        if isinstance(item, dict):
            _validate_task(state, str(task_id), item, diag)
        else:
            diag.error("task-invalid", f"items.{task_id}", "task must be an object")
    _validate_cycle(state, diag)
    referenced = {
        ref
        for item in items.values()
        if isinstance(item, dict)
        for ref in (item.get("adr_refs") or [])
    }
    for adr_id, adr in adrs.items():
        if (
            isinstance(adr, dict)
            and adr.get("status") == "accepted"
            and adr_id not in referenced
        ):
            diag.error(
                "adr-orphan",
                f"adrs.{adr_id}",
                "accepted ADR has no task implementing it",
            )
    open_items = [
        (task_id, item)
        for task_id, item in items.items()
        if isinstance(item, dict)
        and item.get("kind") != "epic"
        and item.get("status") == "open"
    ]
    for index, (left_id, left) in enumerate(open_items):
        for right_id, right in open_items[index + 1 :]:
            for key in ("exclusive_keys", "resources"):
                shared = set(left.get(key) or []) & set(right.get(key) or [])
                if shared:
                    diag.warn(
                        "task-conflict",
                        f"items.{left_id}",
                        f"conflicts with {right_id} on {key}: {', '.join(sorted(shared))}",
                    )
            if _scope_overlap(left.get("scope") or [], right.get("scope") or []):
                diag.warn(
                    "scope-overlap",
                    f"items.{left_id}",
                    f"scope overlaps with {right_id}; scheduling serializes",
                )
    return diag


def validate_plan(plan: str = "default") -> dict[str, Any]:
    """Validate the plan, ADR completeness, task graph, evidence and traceability."""
    name = _plan_name(plan)
    state = _load(name)
    diag = _collect_diagnostics(state)
    counts = dict.fromkeys(TASK_STATUSES, 0)
    for item in state.get("items", {}).values():
        if isinstance(item, dict):
            status = str(item.get("status", "open"))
            counts[status] = counts.get(status, 0) + 1
    return {
        "ok": not diag.errors,
        "plan": name,
        "revision": int(state.get("revision", 1)),
        "hash": plan_hash(state),
        "errors": diag.errors,
        "warnings": diag.warnings,
        "counts": counts,
        "adrs": len(state.get("adrs", {})),
        "tasks": len(state.get("items", {})),
    }


def _scope_glob_prefix(pattern: str) -> str:
    text = pattern.strip().lstrip("./").rstrip("/")
    for index, char in enumerate(text):
        if char in "*?[":
            return text[:index].rstrip("/")
    return text


def _scope_pair_conflict(left: str, right: str) -> bool:
    a = left.strip().lstrip("./").rstrip("/")
    b = right.strip().lstrip("./").rstrip("/")
    if not a or not b:
        return False
    if a == b:
        return True
    if a.startswith(b + "/") or b.startswith(a + "/"):
        return True
    if any(char in a for char in "*?[") or any(char in b for char in "*?["):
        pa = _scope_glob_prefix(a)
        pb = _scope_glob_prefix(b)
        if not pa or not pb:
            return True
        if pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/"):
            return True
    return False


def _scope_overlap(left: object, right: object) -> bool:
    left_list = left if isinstance(left, list) else []
    right_list = right if isinstance(right, list) else []
    for a in left_list:
        for b in right_list:
            if isinstance(a, str) and isinstance(b, str) and _scope_pair_conflict(a, b):
                return True
    return False


def _task_conflicts(
    left_id: str, left: dict[str, Any], right_id: str, right: dict[str, Any]
) -> list[str]:
    reasons: list[str] = []
    for key in ("exclusive_keys", "resources"):
        shared = sorted(set(left.get(key) or []) & set(right.get(key) or []))
        if shared:
            reasons.append(f"{key}: {', '.join(shared)}")
    if _scope_overlap(left.get("scope"), right.get("scope")):
        reasons.append(f"scope overlaps {left_id} and {right_id}")
    return reasons


def list_tasks(
    status: str | None = None,
    kind: str | None = None,
    parent: str | None = None,
    plan: str = "default",
) -> dict[str, Any]:
    """List plan tasks with derived readiness, blockers and counts."""
    name = _plan_name(plan)
    state = _load(name)
    if status is not None and status not in TASK_STATUSES:
        raise ValueError("status filter must be a task status")
    if kind is not None and kind not in PLAN_KINDS:
        raise ValueError("kind filter must be a plan task kind")
    if parent is not None and parent not in state["items"]:
        raise ValueError(f"unknown parent epic {parent!r}")
    items: list[dict[str, Any]] = []
    for task_id, item in sorted(state.get("items", {}).items()):
        if not isinstance(item, dict):
            continue
        if status is not None and item.get("status") != status:
            continue
        if kind is not None and item.get("kind") != kind:
            continue
        if parent is not None and item.get("parent") != parent:
            continue
        items.append(_public_item(state, task_id, item))
    counts = dict.fromkeys(TASK_STATUSES, 0)
    for item in state.get("items", {}).values():
        if isinstance(item, dict):
            value = str(item.get("status", "open"))
            counts[value] = counts.get(value, 0) + 1
    return {
        "plan": name,
        "status": state.get("status"),
        "counts": counts,
        "items": items,
    }


def show_task(task_id: str, plan: str = "default") -> dict[str, Any]:
    """Return one plan task with evidence definitions, records and readiness."""
    name = _plan_name(plan)
    state = _load(name)
    item = _item(state, task_id)
    return _public_item(state, task_id, item)


def block_task(
    task_id: str,
    reason: str,
    code: str = "blocked",
    details: dict[str, Any] | None = None,
    plan: str = "default",
) -> dict[str, Any]:
    """Block an open or active task with a structured reason and release its claim."""
    name = _plan_name(plan)
    reason_text = _text(reason, "reason")
    code_text = _text(code, "code")
    if details is not None and not isinstance(details, dict):
        raise ValueError("details must be an object")
    with _plan_lock(name):
        state = _load(name)
        item = _item(state, task_id)
        if item.get("status") not in ("open", "active", "blocked"):
            raise ValueError(
                f"{task_id} is {item.get('status')}; only open or active can block"
            )
        item["status"] = "blocked"
        item["blocked_reason"] = reason_text
        item["blocked_code"] = code_text
        item["blocked_details"] = copy.deepcopy(details) if details is not None else {}
        item["current_claim"] = None
        _save(name, state)
        return _public_item(state, task_id, item)


def unblock_task(task_id: str, plan: str = "default") -> dict[str, Any]:
    """Return a blocked task to open; frozen criteria and evidence history stay."""
    name = _plan_name(plan)
    with _plan_lock(name):
        state = _load(name)
        if state.get("status") != "accepted":
            _require_draft(state)
        item = _item(state, task_id)
        if item.get("status") != "blocked":
            raise ValueError(f"{task_id} is {item.get('status')}, not blocked")
        item["status"] = "open"
        item["blocked_reason"] = None
        item["blocked_code"] = None
        item["blocked_details"] = {}
        _save(name, state)
        return _public_item(state, task_id, item)


def cancel_task(task_id: str, plan: str = "default") -> dict[str, Any]:
    """Cancel a draft task, releasing any claim and keeping its history."""
    name = _plan_name(plan)
    with _plan_lock(name):
        state = _load(name)
        if state.get("status") == "accepted":
            raise ValueError(
                "an accepted plan is frozen; open_revision to cancel tasks"
            )
        item = _item(state, task_id)
        if item.get("status") in ("done", "cancelled"):
            raise ValueError(
                f"{task_id} is {item.get('status')} and cannot be cancelled"
            )
        item["status"] = "cancelled"
        item["blocked_reason"] = None
        item["blocked_code"] = None
        item["current_claim"] = None
        _save(name, state)
        return _public_item(state, task_id, item)


def schedule_plan(plan: str = "default") -> dict[str, Any]:
    """Return ready leaves, blockers, conflict pairs and the safe launch wave."""
    name = _plan_name(plan)
    state = _load(name)
    max_parallel = int(state.get("meta", {}).get("max_parallel", 4))
    active: list[tuple[str, dict[str, Any]]] = [
        (task_id, item)
        for task_id, item in sorted(state.get("items", {}).items())
        if isinstance(item, dict) and item.get("status") == "active"
    ]
    ready_ids: list[str] = []
    blocked: list[dict[str, Any]] = []
    for task_id, item in sorted(
        state.get("items", {}).items(), key=lambda pair: int(str(pair[0])[1:])
    ):
        if not isinstance(item, dict) or item.get("kind") == "epic":
            continue
        if item.get("status") != "open":
            continue
        ready, blocked_by = _ready_info(state, task_id)
        if ready:
            ready_ids.append(task_id)
        else:
            blocked.append({"id": task_id, "blocked_by": blocked_by})
    conflicts: list[dict[str, Any]] = []
    ready_items = [(tid, state["items"][tid]) for tid in ready_ids]
    for index, (left_id, left) in enumerate(ready_items):
        for right_id, right in ready_items[index + 1 :]:
            conflicts.extend(
                {"a": left_id, "b": right_id, "reason": reason}
                for reason in _task_conflicts(left_id, left, right_id, right)
            )
    launch: list[str] = []
    slots = max(0, max_parallel - len(active))
    for task_id in ready_ids:
        if len(launch) >= slots:
            break
        candidate = state["items"][task_id]
        conflict_with_active = False
        for active_id, active_item in active:
            if _task_conflicts(task_id, candidate, active_id, active_item):
                conflict_with_active = True
                break
        if conflict_with_active:
            continue
        conflict_with_launch = False
        for picked_id in launch:
            if _task_conflicts(
                task_id, candidate, picked_id, state["items"][picked_id]
            ):
                conflict_with_launch = True
                break
        if conflict_with_launch:
            continue
        launch.append(task_id)
    return {
        "plan": name,
        "status": state.get("status"),
        "max_parallel": max_parallel,
        "slots": slots,
        "active": [
            {"id": task_id, "claim": item.get("current_claim")}
            for task_id, item in active
        ],
        "ready": ready_ids,
        "launch": launch,
        "blocked": blocked,
        "conflicts": conflicts,
    }


def _claim_task_locked(
    state: dict[str, Any],
    task_id: str,
    worktree: str,
    branch: str,
    session: str,
) -> dict[str, Any]:
    item = _item(state, task_id)
    if item.get("kind") == "epic":
        raise ValueError("an epic is not workable; claim its subtasks")
    if item.get("status") != "open":
        raise ValueError(f"{task_id} is {item.get('status')}, not open")
    ready, blocked_by = _ready_info(state, task_id)
    if not ready:
        raise ValueError(f"{task_id} is not ready; waiting on {', '.join(blocked_by)}")
    active = [
        (tid, other)
        for tid, other in state.get("items", {}).items()
        if isinstance(other, dict) and other.get("status") == "active"
    ]
    max_parallel = int(state.get("meta", {}).get("max_parallel", 4))
    if len(active) >= max_parallel:
        raise ValueError(
            f"max_parallel {max_parallel} reached; wait for an active task"
        )
    for other_id, other in active:
        reasons = _task_conflicts(task_id, item, other_id, other)
        if reasons:
            raise ValueError(
                f"{task_id} conflicts with active {other_id}: {'; '.join(reasons)}"
            )
    worktree_text = _text(worktree, "worktree")
    branch_text = _text(branch, "branch")
    session_text = _text(session, "session")
    claim = {
        "worktree": worktree_text,
        "branch": branch_text,
        "session": session_text,
        "claimed_at": time.time(),
    }
    item["status"] = "active"
    item["frozen"] = True
    item["current_claim"] = claim
    claims = item.get("claims")
    if not isinstance(claims, list):
        claims = []
    claims.append(copy.deepcopy(claim))
    item["claims"] = claims
    return item


def claim_task(
    task_id: str,
    worktree: str,
    branch: str,
    session: str = "build",
    plan: str = "default",
) -> dict[str, Any]:
    """Lease a ready leaf task for parallel work; multiple active tasks are allowed."""
    name = _plan_name(plan)
    with _plan_lock(name):
        state = _load(name)
        _require_accepted(state)
        item = _claim_task_locked(state, task_id, worktree, branch, session)
        _save(name, state)
        return _public_item(state, task_id, item)


def record_evidence(
    task_id: str,
    attempt: int,
    sha: str,
    check_id: str,
    status: str,
    exit_code: int | None = None,
    output: object = "",
    artifacts: list[str] | None = None,
    actor: str = "build",
    plan: str = "default",
) -> dict[str, Any]:
    """Append an evidence record bound to one task attempt, sha and evidence id."""
    name = _plan_name(plan)
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise ValueError("attempt must be a positive integer")
    sha_text = _text(sha, "sha")
    evidence_id = _text(check_id, "check_id")
    if status not in ("passed", "failed"):
        raise ValueError("status must be 'passed' or 'failed'")
    if exit_code is not None and (
        isinstance(exit_code, bool) or not isinstance(exit_code, int)
    ):
        raise ValueError("exit_code must be an integer or null")
    artifacts_list = _str_list(artifacts, "artifacts")
    with _plan_lock(name):
        state = _load(name)
        _require_accepted(state)
        item = _item(state, task_id)
        if item.get("kind") != "epic" and item.get("status") != "active":
            raise ValueError(
                f"{task_id} is {item.get('status')}; claim it before recording evidence"
            )
        if item.get("kind") == "epic" and item.get("status") != "open":
            raise ValueError(
                f"epic {task_id} is {item.get('status')}; evidence cannot be recorded"
            )
        definitions = {
            entry.get("id")
            for entry in item.get("evidence", [])
            if isinstance(entry, dict)
        }
        if evidence_id not in definitions:
            raise ValueError(
                f"{task_id} has no evidence {evidence_id!r}; evidence ids are "
                + ", ".join(sorted(str(value) for value in definitions if value))
            )
        records = item.get("evidence_records")
        if not isinstance(records, list):
            records = []
        records.append(
            {
                "seq": len(records) + 1,
                "attempt": attempt,
                "sha": sha_text,
                "check_id": evidence_id,
                "status": status,
                "exit_code": exit_code,
                "output": _trim(output if isinstance(output, str) else ""),
                "artifacts": artifacts_list,
                "actor": _text(actor, "actor"),
                "recorded_at": time.time(),
            }
        )
        item["evidence_records"] = records
        _save(name, state)
        return _public_item(state, task_id, item)


def _latest_passed(item: dict[str, Any], sha: str) -> tuple[bool, list[str]]:
    evidence = item.get("evidence", [])
    if not isinstance(evidence, list) or not evidence:
        return False, ["no evidence definitions"]
    records = item.get("evidence_records")
    if not isinstance(records, list):
        records = []
    missing: list[str] = []
    for definition in evidence:
        if not isinstance(definition, dict):
            missing.append("corrupt")
            continue
        evidence_id = str(definition.get("id", ""))
        latest = None
        for record in records:
            if (
                isinstance(record, dict)
                and record.get("check_id") == evidence_id
                and record.get("sha") == sha
            ):
                latest = record
        if not isinstance(latest, dict) or latest.get("status") != "passed":
            missing.append(evidence_id)
    return len(missing) == 0, missing


def complete_task(
    task_id: str, integrated_sha: str, plan: str = "default"
) -> dict[str, Any]:
    """Complete a task only with passing evidence recorded at the integrated sha."""
    name = _plan_name(plan)
    sha_text = _text(integrated_sha, "integrated_sha")
    with _plan_lock(name):
        state = _load(name)
        _require_accepted(state)
        item = _item(state, task_id)
        if item.get("status") in ("done", "cancelled"):
            raise ValueError(f"{task_id} is already {item.get('status')}")
        kind = item.get("kind")
        if kind == "epic":
            if item.get("status") != "open":
                raise ValueError(f"epic {task_id} is {item.get('status')}, not open")
            children = [
                child_id
                for child_id, child in state.get("items", {}).items()
                if isinstance(child, dict) and child.get("parent") == task_id
            ]
            if len(children) < 2:
                raise ValueError(f"epic {task_id} needs at least two subtasks")
            unfinished = [
                child_id
                for child_id in children
                if state["items"][child_id].get("status") != "done"
            ]
            if unfinished:
                raise ValueError(
                    f"epic {task_id} has unfinished subtasks: {', '.join(sorted(unfinished))}"
                )
            passed, missing = _latest_passed(item, sha_text)
            if not passed:
                raise ValueError(
                    f"epic {task_id} lacks passing integration evidence at {sha_text}: {', '.join(missing)}"
                )
            item["status"] = "done"
            item["validated_by"] = "evidence-records"
            item["completed_sha"] = sha_text
            _save(name, state)
            return _public_item(state, task_id, item)
        if item.get("status") != "active":
            raise ValueError(f"{task_id} is {item.get('status')}, not active")
        if kind == "user-review":
            review = item.get("user_review")
            if not isinstance(review, dict) or review.get("verdict") != "accepted":
                raise ValueError(f"{task_id} needs an accepted user-review verdict")
            if not review.get("evidence_hash") or not review.get("answer_ref"):
                raise ValueError(
                    f"{task_id} user-review needs evidence_hash and answer_ref"
                )
            item["status"] = "done"
            item["validated_by"] = "user-review"
            item["completed_sha"] = sha_text
            item["current_claim"] = None
            _save(name, state)
            return _public_item(state, task_id, item)
        passed, missing = _latest_passed(item, sha_text)
        if not passed:
            raise ValueError(
                f"{task_id} lacks passing evidence at {sha_text}: {', '.join(missing)}"
            )
        item["status"] = "done"
        item["validated_by"] = "evidence-records"
        item["completed_sha"] = sha_text
        item["current_claim"] = None
        _save(name, state)
        return _public_item(state, task_id, item)


def reopen_task(
    task_id: str,
    sha: str,
    reason: str,
    findings: list[str] | None = None,
    plan: str = "default",
) -> dict[str, Any]:
    """Reopen a done or blocked task after a post-rebase failure or finding."""
    name = _plan_name(plan)
    sha_text = _text(sha, "sha")
    reason_text = _text(reason, "reason")
    with _plan_lock(name):
        state = _load(name)
        _require_accepted(state)
        item = _item(state, task_id)
        if item.get("status") not in ("done", "blocked"):
            raise ValueError(
                f"{task_id} is {item.get('status')}; only done or blocked can reopen"
            )
        reopenings = item.get("reopenings")
        if not isinstance(reopenings, list):
            reopenings = []
        reopenings.append(
            {
                "sha": sha_text,
                "reason": reason_text,
                "findings": _str_list(findings, "findings"),
                "reopened_at": time.time(),
            }
        )
        item["reopenings"] = reopenings
        item["status"] = "open"
        item["blocked_reason"] = None
        item["blocked_code"] = None
        item["blocked_details"] = {}
        item["current_claim"] = None
        item["completed_sha"] = None
        _save(name, state)
        return _public_item(state, task_id, item)


def raise_replan(
    task_id: str,
    kind: str,
    question: str,
    evidence_refs: list[str] | None = None,
    plan: str = "default",
) -> dict[str, Any]:
    """Record a structured plan defect from Build and block the task for replanning."""
    name = _plan_name(plan)
    kind_text = _text(kind, "kind")
    question_text = _text(question, "question")
    refs = _str_list(evidence_refs, "evidence_refs")
    with _plan_lock(name):
        state = _load(name)
        _require_accepted(state)
        item = _item(state, task_id)
        if item.get("status") in ("done", "cancelled"):
            raise ValueError(
                f"{task_id} is {item.get('status')} and cannot request replan"
            )
        next_replan = int(state.get("next_replan", 1))
        replan_id = f"r{next_replan}"
        replan = {
            "id": replan_id,
            "task_id": task_id,
            "kind": kind_text,
            "question": question_text,
            "evidence_refs": refs,
            "status": "open",
            "created_at": time.time(),
        }
        replans = state.get("replans")
        if not isinstance(replans, list):
            replans = []
        replans.append(replan)
        state["replans"] = replans
        state["next_replan"] = next_replan + 1
        item["status"] = "blocked"
        item["blocked_reason"] = f"replan {replan_id}: {question_text}"
        item["blocked_code"] = "replan_requested"
        item["blocked_details"] = {"replan_id": replan_id, "kind": kind_text}
        item["current_claim"] = None
        _save(name, state)
        return {"replan": replan, "item": _public_item(state, task_id, item)}


def record_user_review(
    task_id: str,
    verdict: str,
    evidence_hash: str,
    answer_ref: str,
    plan: str = "default",
) -> dict[str, Any]:
    """Record the user's verdict for a user-review task; accepted or rejected."""
    name = _plan_name(plan)
    if verdict not in ("accepted", "rejected"):
        raise ValueError("verdict must be 'accepted' or 'rejected'")
    with _plan_lock(name):
        state = _load(name)
        _require_accepted(state)
        item = _item(state, task_id)
        if item.get("kind") != "user-review":
            raise ValueError(f"{task_id} is not a user-review task")
        if item.get("status") != "active":
            raise ValueError(
                f"{task_id} is {item.get('status')}; claim the review before verdict"
            )
        item["user_review"] = {
            "verdict": verdict,
            "evidence_hash": _text(evidence_hash, "evidence_hash"),
            "answer_ref": _text(answer_ref, "answer_ref"),
            "recorded_at": time.time(),
        }
        if verdict == "rejected":
            item["status"] = "blocked"
            item["blocked_reason"] = "user-review rejected"
            item["blocked_code"] = "user-review-rejected"
            item["current_claim"] = None
        _save(name, state)
        return _public_item(state, task_id, item)


def accept_plan(
    plan: str, revision_hash: str, accepted_by: str, answer_ref: str
) -> dict[str, Any]:
    """Host/user action: validate and freeze the plan at its revision hash."""
    name = _plan_name(plan)
    accepted_hash = _text(revision_hash, "revision_hash")
    with _plan_lock(name):
        state = _load(name)
        _require_draft(state)
        current = plan_hash(state)
        if accepted_hash != current:
            raise ValueError(
                f"plan hash is {current}, not {accepted_hash}; render and review it"
            )
        diag = _collect_diagnostics(state)
        if diag.errors:
            first = diag.errors[0]
            raise ValueError(
                f"plan is not valid ({len(diag.errors)} errors): {first['code']} at {first['path']}: {first['message']}"
            )
        active = [
            task_id
            for task_id, item in state.get("items", {}).items()
            if isinstance(item, dict) and item.get("status") == "active"
        ]
        if active:
            raise ValueError(
                f"cannot accept a plan with active tasks: {', '.join(sorted(active))}"
            )
        acceptance = {
            "revision": int(state.get("revision", 1)),
            "hash": current,
            "accepted_by": _text(accepted_by, "accepted_by"),
            "answer_ref": _text(answer_ref, "answer_ref"),
            "accepted_at": time.time(),
        }
        acceptances = state.get("acceptances")
        if not isinstance(acceptances, list):
            acceptances = []
        acceptances.append(acceptance)
        state["acceptances"] = acceptances
        state["status"] = "accepted"
        _save(name, state)
        return _public_plan(state)


def open_revision(plan: str, base_hash: str) -> dict[str, Any]:
    """Host/user action: open a new draft revision from an accepted plan."""
    name = _plan_name(plan)
    expected = _text(base_hash, "base_hash")
    with _plan_lock(name):
        state = _load(name)
        _require_accepted(state)
        if expected != plan_hash(state):
            raise ValueError("base_hash does not match the accepted plan revision")
        state["revision"] = int(state.get("revision", 1)) + 1
        state["status"] = "draft"
        _save(name, state)
        return _public_plan(state)


def plan_render(plan: str = "default") -> dict[str, Any]:
    """Render the plan, ADR log, tasks and validation summary for user review."""
    name = _plan_name(plan)
    state = _load(name)
    diag = _collect_diagnostics(state)
    meta = state.get("meta", {})
    lines: list[str] = [f"# Plan {name}", ""]
    lines.append(f"Status: {state.get('status')} (revision {state.get('revision')})")
    lines.append(f"Hash: {plan_hash(state)}")
    lines.append("")
    lines.append("## Goal")
    lines.append(str(meta.get("goal", "")))
    lines.append("")
    lines.append("## Success criteria")
    lines.extend(f"- {item}" for item in meta.get("success_criteria", []) or [])
    lines.append("")
    lines.append("## Git policy")
    git = meta.get("git", {}) if isinstance(meta.get("git"), dict) else {}
    lines.append(
        f"target={git.get('target_branch')} worktree={git.get('worktree_mode')} "
        f"integration={git.get('integration')} commit={git.get('commit_format')} "
        f"push={git.get('push')} max_parallel={meta.get('max_parallel')}"
    )
    lines.append("")
    lines.append("## ADR log")
    for adr_id, adr in sorted(state.get("adrs", {}).items()):
        if not isinstance(adr, dict):
            continue
        chosen = (adr.get("user_decision") or {}).get("chosen_option") or (
            adr.get("outcome") or {}
        ).get("chosen_option", "")
        lines.append(
            f"- {adr_id} [{adr.get('status')}] {adr.get('title')} "
            f"(hash {_adr_hash(adr)[:12]}, chosen: {chosen or 'none'})"
        )
        lines.extend(
            f"  - option: {option.get('name')}"
            for option in adr.get("options", []) or []
            if isinstance(option, dict)
        )
        lines.extend(
            f"  - negative: {consequence}"
            for consequence in (adr.get("consequences") or {}).get("bad", []) or []
        )
    lines.append("")
    lines.append("## Tasks")
    for task_id, item in sorted(
        state.get("items", {}).items(), key=lambda pair: int(str(pair[0])[1:])
    ):
        if not isinstance(item, dict):
            continue
        ready, blocked_by = _ready_info(state, task_id)
        blocker_text = f" blocked_by={','.join(blocked_by)}" if blocked_by else ""
        lines.append(
            f"- {task_id} [{item.get('status')}] {item.get('kind')} "
            f"{item.get('size')} {item.get('title')} ready={ready}{blocker_text}"
        )
        if item.get("status") == "blocked":
            code = item.get("blocked_code") or "blocked"
            reason = item.get("blocked_reason") or "(no reason recorded)"
            lines.append(f"  - blocked: {code}: {reason}")
        lines.append(f"  - deliverable: {item.get('deliverable', '')}")
        if item.get("depends_on"):
            lines.append(f"  - depends_on: {', '.join(item.get('depends_on', []))}")
        if item.get("adr_refs"):
            lines.append(f"  - adrs: {', '.join(item.get('adr_refs', []))}")
        lines.extend(
            f"  - evidence {evidence.get('id')} ({evidence.get('kind')}): "
            f"{evidence.get('statement')}"
            for evidence in item.get("evidence", []) or []
            if isinstance(evidence, dict)
        )
        lines.extend(
            f"  - result {record.get('check_id')} @ {record.get('sha')} "
            f"attempt {record.get('attempt')}: {record.get('status')}"
            for record in item.get("evidence_records", []) or []
            if isinstance(record, dict)
        )
    lines.append("")
    lines.append("## Validation")
    if diag.errors:
        lines.extend(
            f"- ERROR {error['code']} {error['path']}: {error['message']}"
            for error in diag.errors
        )
    else:
        lines.append("- ok")
    lines.extend(
        f"- WARN {warning['code']} {warning['path']}: {warning['message']}"
        for warning in diag.warnings
    )
    return {
        "plan": name,
        "markdown": "\n".join(lines) + "\n",
        "ok": not diag.errors,
        "hash": plan_hash(state),
        "errors": diag.errors,
        "warnings": diag.warnings,
    }
