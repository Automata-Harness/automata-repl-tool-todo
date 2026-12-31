# replen-tool-todo

Python REPL-Tool providing the `replen.todo` namespace for a session-scoped evidence-gated todolist plus workspace plans, one-decision ADRs and parallel task execution.

## Status

Pre-1.0, source-only. The tool is distributed as source, not published to PyPI. `dev` is the default integration branch and `main` is release-only. Feature and fix PRs target `dev` and are squash-merged; release PRs target `main` from `dev` with a merge commit. GitHub Actions workflows are currently disabled; run the local gates.

## Build and test

Prerequisites: Python 3.14. There is no build step; run the tests directly:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_*.py'
```

The local gate checks formatting and lint with the pinned `ruff` and `ty` versions in `requirements-dev.txt`, then runs the unittest suite:

```sh
bash scripts/ci/gates.sh
```

## Package layout

| File                   | Contents                                                                                          |
| ---------------------- | ------------------------------------------------------------------------------------------------- |
| `tool.toml`            | Manifest for package `todo`, namespace `replen.todo`, tool declarations, prompt and permissions   |
| `todo.py`              | Session todolist in `$REPLEN_SESSION_DIR/todo.json`: readiness, dependencies, checks and evidence |
| `plan.py`              | Workspace plans, ADRs, tasks, evidence records and replan flow in `.replen/plans/<name>.json`     |
| `tests/`               | Manifest contract tests, plan/ADR/task behavior tests and session pointer tests                   |
| `requirements-dev.txt` | Pinned `ruff` and `ty` versions used by the gate                                                  |

Plan tools also write a session pointer at `$REPLEN_SESSION_DIR/plan.json` so the Todolist panel can show the session's plan. Permissions are read/write for `.replen/sessions` and `.replen/plans`, `network = false` and `subprocess = true` for session item checks.

## Quickstart

Install the package into a workspace tool layer and validate it:

```sh
mkdir -p .replen/tools/todo
cp tool.toml todo.py plan.py .replen/tools/todo/
replen extensions tools validate --root .
```

In a Python terminal, drive the session list or a workspace plan:

```python
replen.todo.add_item(
    title="Inspect parser",
    checks=[{"kind": "command", "command": "cargo test -p replen-core"}],
)
replen.todo.list_items()
replen.todo.plan_set_meta(goal="Ship the change", success_criteria=["tests pass"])
```

## Documentation

- Manifest and tool contracts: [tool.toml](tool.toml), [todo.py](todo.py), [plan.py](plan.py)
- Umbrella docs: [extensions](../replen/docs/extensions.md), [repl terminals](../replen/docs/repl-terminals.md), [install](../replen/docs/install.md), [configuration](../replen/docs/configuration.md)

## Contributing

Use Angular commit messages with a DCO `Signed-off-by:` trailer (`git commit -s`), and open PRs against `dev`. See [CONTRIBUTING.md](CONTRIBUTING.md), [GOVERNANCE.md](GOVERNANCE.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

Install hooks with `bash scripts/install-hooks.sh`. Run `bash scripts/ci/gates.sh`, `bash scripts/gates/config.sh` and `python3 scripts/ci/hygiene.py` before review; a missing tool is exit 2, never green. GitHub Actions workflows are currently disabled.

## Security

Follow [SECURITY.md](SECURITY.md) to report vulnerabilities; do not open a public issue for an exploitable defect.

## License

Licensed under MIT OR Apache-2.0. See [LICENSE-MIT](LICENSE-MIT) and [LICENSE-APACHE](LICENSE-APACHE).
