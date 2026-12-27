# automata-repl-tool-todo - project facts

Read `~/workspace/automata/AGENTS.md` first; global policy is
`~/.config/opencode/AGENTS.md`.

Python REPL-Tool for session todolists, workspace plans and ADRs. Gate: `ruff format --check .`, `ruff check .`, `ty check .`, then `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_*.py'`.

Commit with Angular + DCO as in the workspace policy. Keep secrets, runtime
state, caches and built binaries out of git.
