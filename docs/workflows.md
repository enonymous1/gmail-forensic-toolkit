# Workflows

GitHub Actions and Dependabot configuration for this repo: what runs,
who publishes each action, and what it is for. Update this file in the
same commit as any workflow change.

## CI — `.github/workflows/ci.yml`

Runs on every push to `main` and on every pull request. One `test` job
across a matrix of Ubuntu and Windows runners × Python 3.10–3.13,
plus macOS on Python 3.13 only (the macOS 3.10–3.12 legs were
cancelled in queue on consecutive runs — runner starvation, never
started — so they are excluded), mirroring the local gate set so CI
catches what local delivery should:

1. Install: `pip install -e ".[dev]"`.
2. Lint and format: `ruff check src tests scripts` and
   `ruff format --check src tests scripts` (the `scripts/` scope
   matters — the standalone scripts are linted like the package).
3. Type check: `mypy src`.
4. Tests: `pytest -q`, then a second `pytest -q` leg with
   `FORCE_COLOR=1` so colourised CLI output paths are exercised.

### Actions used

- [`actions/checkout@v7`](https://github.com/actions/checkout) —
  GitHub's official action; checks the repo out onto the runner.
  Typical usage: the first step of nearly every workflow.
- [`actions/setup-python@v7`](https://github.com/actions/setup-python)
  — GitHub's official action; installs the matrix Python version and
  puts it on `PATH`. Typical usage: right after checkout in any
  Python CI job.

Both are bumped as a pair (Dependabot's grouped github-actions PR
moves them together); verify a new major exists in the action's own
repo before adopting it.

## Dependabot — `.github/dependabot.yml`

[GitHub Dependabot](https://docs.github.com/en/code-security/dependabot)
opens grouped update PRs monthly for two ecosystems:

- `pip` — the runtime and dev dependencies declared in
  `pyproject.toml`, grouped into one PR (`groups.pip`).
- `github-actions` — the action pins in `.github/workflows/`,
  grouped into one PR so paired actions move together.

Monthly grouped PRs keep updates reviewable instead of a drip of
single-dependency PRs. Security updates are not on this schedule;
GitHub raises those separately when enabled in repo settings.
