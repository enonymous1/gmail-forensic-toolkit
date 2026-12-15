# AGENTS.md

Gmail forensic toolkit: a Python CLI (`gmail-toolkit`, Typer) that
archives Gmail locally as forensic Markdown reports, organises them
with labels, and serves a read-only Flask viewer over the exports.
The defining constraint: exports are evidence — the viewer never
contacts Gmail and never modifies an export.

## Commands

- Install: `pip install -e ".[dev]"` (Python >= 3.10; CI matrix
  3.10–3.13 on Ubuntu/Windows/macOS)
- Run viewer: `gmail-toolkit serve` (localhost only; `--exports-dir`,
  `--port` options)
- Test: `pytest -q` · Single test: `pytest -q tests/<file>.py -k <name>`
- Lint/format/typecheck: `ruff check src tests scripts`,
  `ruff format --check src tests scripts`, `mypy src`

Done means the full gate passes in order — ruff check, ruff format
check, mypy, `pytest -q`, and `FORCE_COLOR=1 pytest -q` — reported
with real numbers. Never claim a gate passed without running it.

## Boundaries

Always:
- Keep the viewer read-only and localhost-only; it serves files under
  the exports dir and makes no Gmail calls.
- Plan-first for anything that mutates Gmail (labels, filters,
  messages): print the plan, require explicit apply.
- Fictional fixtures only in tests; real mail, exports, and
  credentials never enter the repo.
- Version bump trio together: `src/gmail_toolkit/__init__.py`,
  `pyproject.toml`, `tests/test_cli.py` assertions, plus a CHANGELOG
  entry.

Ask first:
- Adding a dependency; changing the index schema, report frontmatter
  shape, or CLI contract; any live Gmail mutation run.

Never:
- Commit `exports/`, `derived/`, `plans/`, `credentials/`, `logs/`,
  or `brands.json` (all git-ignored; they hold real data).
- Weaken guard tests (viewer link/theme guards, quota/dedup tests)
  to go green.
- Amend or rebase a commit after its zip has been delivered.

## Further context

- `README.md` — user docs and command reference; keep truthful when
  behavior changes.
- `WORKFLOW.md` — end-to-end operating workflow; read before changing
  command sequencing.
- `KNOWN_ISSUES.md` — recorded external failures; check before
  re-diagnosing a known Gmail API behaviour.
- `docs/workflows.md` — CI/Dependabot inventory; update with any
  workflow change.
- `scripts/README.md` — the standalone scripts and their usage.
