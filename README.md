# Gmail Forensic Toolkit

[![CI](https://github.com/enonymous1/gmail-forensic-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/enonymous1/gmail-forensic-toolkit/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](pyproject.toml)

A Python CLI that archives a Gmail mailbox locally as forensic Markdown
reports — one file per message, classified, with tracking indicators —
then organises the live inbox with labels derived from that archive.
It also imports Google Takeout `.mbox` files offline into the same
layout, exports the label and filter inventories and Google Calendar
events, and serves a read-only local viewer over the exports. Nothing
is uploaded anywhere; the archive on disk is the product.

- **Archive** a sender, the newest messages, or a whole Takeout as
  Markdown reports with YAML frontmatter (brand, sender, date, type,
  scope, labels, tracking counts, structured indicators).
- **Dedupe** on the RFC `Message-ID`, so live archives and Takeout
  imports skip each other's messages instead of writing copies.
- **Organise** the live inbox under brand labels from a reviewed plan
  file; every Gmail-mutating command is plan-first with an explicit
  apply step.
- **Clean up labels and filters**: merge duplicate brand labels,
  re-file sender-string labels, consolidate per-sender filters into
  one per domain.
- **Search** the archive through a SQLite FTS5 index (a derived cache;
  deleting it loses nothing), and tag reports in a sidecar database
  that never touches the evidence.
- **Browse** it all in a localhost-only, read-only Flask viewer —
  reports, senders, brands, dates, labels, filters, deals, calendar.
- **Export** label/filter inventories as JSON (filters also as Gmail's
  own import XML) and calendars/events as CSV.

For the end-to-end operating procedure — Takeout in, review, plan,
apply — see [WORKFLOW.md](WORKFLOW.md). Server-side Gmail failures and
other known issues are in [KNOWN_ISSUES.md](KNOWN_ISSUES.md).

## Screenshots

The read-only local viewer (`gmail-toolkit serve`), light and dark,
over synthetic fixture data — every brand and message invented.
Capture details are in
[screenshots/manifest.json](screenshots/manifest.json).

Reports workspace: brand sidebar, report grid, inspector pane.

<img src="screenshots/reports-light.png" alt="Reports workspace, light theme" width="49%">
<img src="screenshots/reports-dark.png" alt="Reports workspace, dark theme" width="49%">

Deals extracted from archived digests, with prices and savings.

<img src="screenshots/deals-light.png" alt="Deals page, light theme" width="49%">
<img src="screenshots/deals-dark.png" alt="Deals page, dark theme" width="49%">

Label inventory: system labels and the Archive-Brands hierarchy.

<img src="screenshots/labels-light.png" alt="Label inventory, light theme" width="49%">
<img src="screenshots/labels-dark.png" alt="Label inventory, dark theme" width="49%">

## Quickstart

Requires Python 3.10+ and a Google Cloud project with the Gmail API
enabled (plus the Google Calendar API for the calendar commands).

```bash
git clone https://github.com/enonymous1/gmail-forensic-toolkit.git
cd gmail-forensic-toolkit
python -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e .
gmail-toolkit --version
```

One-time Gmail setup:

1. In [Google Cloud Console](https://console.cloud.google.com/), enable
   the Gmail API (and Calendar API if wanted) and create an OAuth2
   credential of type **Desktop application**. If the consent screen is
   in testing mode, add your own account as a test user.
2. Save the downloaded JSON as `credentials/credentials.json` in the
   directory you run the CLI from (git-ignored; never commit it).
3. Run any command; the first run opens a browser for sign-in and saves
   `credentials/token.json`. Delete that file to re-authenticate — a
   stored token only carries the scopes granted when it was created, so
   delete it once before the first `calendar` or `filters` command if
   the token predates those scopes. Override locations with
   `GMAIL_CREDENTIALS_FILE` and `GMAIL_TOKEN_FILE`.

Five scopes are requested:

| Scope | Used for |
|---|---|
| `gmail.readonly` | Reading messages (scrape, archive, digest) |
| `gmail.labels` | Listing and creating labels |
| `gmail.modify` | Moving messages between labels, removing `INBOX` |
| `gmail.settings.basic` | Reading/changing filters (no read-only filters scope exists) |
| `calendar.readonly` | Calendar commands only |

Read-only commands never modify anything. The commands that change
Gmail — `organize`, `labels cleanup/merge/cleanup-senders`,
`messages relabel`, `filters consolidate`, `archive recent --label` —
print a plan or dry run first and only act on an explicit apply.

First archive and a look at it:

```bash
gmail-toolkit scrape discovery --max-results 500   # who is in the mailbox
gmail-toolkit archive recent --limit 10 --save-eml # newest 10, raw bytes kept
gmail-toolkit index build                          # search index over exports/
gmail-toolkit serve                                # http://127.0.0.1:5000
```

No API access handy? `gmail-toolkit mbox import ~/Takeout --save-eml`
imports a Takeout export fully offline — no Gmail API call, no OAuth —
into the same layout. `mbox preview` scopes a large file first and
`mbox verify` proves an import completed; both write nothing.

Multiple accounts: one working directory per account. `credentials/`
and `exports/` belong to the folder you run from, so a second account
is a second folder sharing the installed package; give its viewer a
different `--port`. There is deliberately no cross-account search.

## Command map

Commands are grouped: `gmail-toolkit <group> <command>`. Run
`gmail-toolkit <group> --help` for every option; WORKFLOW.md has the
procedures and sequencing.

| Group | Purpose |
|---|---|
| `scrape discovery` | Unique senders and message counts to `exports/Contact_Directory.csv` |
| `archive contact` / `recent` | Archive one sender, or the newest messages matching a search |
| `mbox import` / `preview` / `verify` | Offline Takeout import, scoping, and completion proof |
| `organize labels` / `plan` / `apply` | Label one sender, or build/edit/apply an organise plan |
| `batch process` | Archive senders from the contact directory in batches |
| `digest summarize` | Recent mailbox activity, one line per message |
| `restore rebuild` | Rebuild reports offline from cached JSON payloads |
| `labels …` | Inventory/details/from-takeout, repair, cleanup, merge, verify, rename-folders, cleanup-senders, rederive-brands |
| `messages relabel` / `extract-deals` | Re-file messages under brand labels; scrape Slickdeals digests to CSV/JSON |
| `filters list` / `import` / `export` / `consolidate` | Filter inventory, web-UI XML round-trip, per-domain consolidation |
| `brands suggest` | Draft a domain→brand mapping from the index |
| `calendar calendars` / `upcoming` / `events` | Calendar and event CSV exports (read-only) |
| `index build` / `update` / `search` / `stats` | SQLite FTS5 index over `exports/` |
| `tags add` / `remove` / `show` / `list` | Investigator tags in a sidecar DB, evidence untouched |
| `exports migrate` | Move `labels/` and `deals/` from `exports/` to `derived/` |
| `serve` | Read-only viewer on localhost (`--exports-dir`, `--port`) |

Standalone scripts built on the toolkit as a library (sender/label
backup check-and-fetch, cashback extraction, Wellfound digests) are
documented in [scripts/README.md](scripts/README.md).

## How it works

Two roots sit side by side in the working directory: `exports/` is the
message archive, `derived/` holds the small aggregates a human wants
to find without digging through thousands of brand folders.

```text
exports/
  <Brand>/<Sender>/   forensic Markdown report (+ .eml with --save-eml)
  index.db            search index (derived cache)
  tags.db             investigator tags (sidecar, not derived)
  filters/            filter inventory + import XML
  calendar/           calendar CSV exports
derived/
  labels/             labels.json, details/, snapshots/
  deals/              <sender>-deals-<timestamp>.csv + .json
```

- **Reports are the store.** Each message becomes one Markdown file
  with frontmatter: brand, sender, recipients, date/timezone, subject,
  Message-ID, type (Email / Meeting / Notification / Draft), scope
  (Direct / Group / Broadcast), Gmail labels, threading and
  authentication headers, attachment names/sizes, tracking-pixel and
  redirect-link counts, and structured indicators (`Urls`, `Domains`,
  `IPs`, `AttachmentSha256`). Live archives also cache the raw
  JSON/HTML/text payloads beside the report, so `restore rebuild` can
  regenerate reports offline. Attachment bytes and raw `.eml` bytes
  are opt-in (`--extract-attachments`, `--save-eml`) and cover newly
  imported/archived messages only — re-runs skip duplicates, so there
  is no backfill.
- **Dedup is by RFC `Message-ID`.** A message already archived from
  either source is skipped, and the skip names the report it matched;
  `--force` archives anyway. Messages without a Message-ID get a
  deterministic fallback id on mbox import so re-runs still dedupe.
  Two messages with the same timestamp and subject get a numeric
  filename suffix instead of overwriting each other.
- **Brands come from the sender's domain.** An explicit brands file
  wins; otherwise the registrable domain is derived
  (`em.target.com` → `Target`), generic/free-mail domains stay
  `Individual`, and sending-infrastructure domains (Mailchimp,
  SendGrid, …) derive from the display name instead. Canonical
  spellings are pinned so a merged duplicate (`Home Depot` /
  `Homedepot`) cannot re-form. See Configuration.
- **The index is a cache, tags are not.** `index build/update` scans
  `exports/` into SQLite + FTS5; search pivots on terms, brand,
  sender, participant, label, tag, and exact indicator values
  (`--domain`, `--ip`, `--url`, `--hash`). Deleting `index.db` is
  always a valid recovery. Tags live in `exports/tags.db` keyed by
  report path, so an index rebuild cannot wipe them.
- **The viewer cannot touch Gmail.** Every route is GET-only, it
  never imports the auth/API modules, binds `127.0.0.1` only (there is
  deliberately no `--host`), and reads only under the exports
  directory. With an index present, home counts and `/reports` answer
  in milliseconds at hundreds of thousands of reports; without one it
  falls back to scanning files. A saved `.eml` gets an "Original HTML"
  preview served under a Content-Security-Policy that blocks every
  external load, so no tracking pixel fires. Never expose it publicly
  or publish real exports to a hosted site.
- **Quota is paced, runs are logged.** API calls book their published
  unit cost against a token bucket (2,400 units/min, 250-unit burst;
  `GMAIL_QUOTA_UNITS_PER_MINUTE` overrides) — below Google's
  documented 6,000/min, because live runs tripped near 3,000/min.
  Transient failures retry with backoff; a quota refusal waits a full
  60 seconds. Every run logs to `logs/<command>/<timestamp>.log`
  (`--log-file` to choose, `GMAIL_AUTO_LOG=0` to disable, `--verbose`
  for debug on stderr), including each API call's method and duration.
- **Old layouts keep working.** Before 2.61.0 the aggregates lived
  under `exports/labels/` and `exports/deals/`. Readers check
  `derived/` first and fall back with a log note; `exports migrate`
  moves them plan-first, never overwriting a destination file.

```mermaid
flowchart LR
    CLI["gmail-toolkit CLI<br/>(Typer, one module per group)"] --> Auth["auth.py<br/>OAuth token + services"]
    Auth --> Gmail["gmail_api.py<br/>paginated + retrying"]
    Auth --> Cal["calendar_api.py<br/>paginated + retrying"]
    Gmail --> GAPI["Gmail API v1"]
    Cal --> CAPI["Calendar API v3"]
    Gmail --> Exports["exports/<br/>Markdown + JSON + CSV"]
    Cal --> Exports
    CLI --> Mbox["mbox import<br/>(Takeout .mbox, offline)"]
    Mbox --> Exports
    Exports --> Index["index<br/>(SQLite + FTS5, derived cache)"]
    Exports --> Viewer["viewer<br/>(Flask, read-only, localhost)"]
```

Example report header, from a synthetic fixture message:

```markdown
---
Brand: Example
Sender: Fictional Sender <sender@example.com>
ToolkitVersion: 2.71.5
Date: '2026-07-21 10:00:00'
Timezone: '-0400'
Subject: 'Security alert: meeting invite'
MessageID: msg-1
Type: Meeting
Scope: Direct (1:1)
Labels:
- INBOX
---

> [!INFO] **Forensic Classification**
> - **Brand**: Example
> - **Category**: Meeting
> - **Focus**: Direct (1:1)
> - **Tracking**: Pixels: 1, Links: 1
```

## Configuration

A brands file is JSON mapping sender domains to brand names;
subdomains match their parent domain. Pass it with `--brands <file>`
on the commands that resolve brands (`archive`, `organize`, `batch`,
`mbox`, `index`, …). With no file, built-in defaults apply (Google,
Microsoft, GitHub, Apple, Amazon, plus canonical-spelling pins) from
`DEFAULT_BRANDS` in `src/gmail_toolkit/branding.py` — no repo file is
read automatically. A `--brands` path that does not exist warns and
falls back to the built-ins. `gmail-toolkit brands suggest` drafts a
mapping from the archive itself for review.

```json
{ "google.com": "Google", "github.com": "GitHub", "amazon.com": "Amazon" }
```

Environment: `GMAIL_CREDENTIALS_FILE`, `GMAIL_TOKEN_FILE`,
`GMAIL_QUOTA_UNITS_PER_MINUTE`, `GMAIL_AUTO_LOG`. Page sizes, batch
sizes, retry budgets, and the 120-second HTTP timeout live in one
`Settings` dataclass (`src/gmail_toolkit/settings.py`).

## Development

```bash
pip install -e ".[dev]"
ruff check src tests scripts
ruff format --check src tests scripts
mypy src
pytest -q
FORCE_COLOR=1 pytest -q
```

All 836 tests run offline against fake Gmail/Calendar services and
synthetic fixtures; no test touches a live Google API or needs
credentials. CI runs the same gates on Ubuntu and Windows across
Python 3.10–3.13, and on macOS with Python 3.13. A live run on your
own account is the remaining check after changes to auth or the API
wrappers.

Layout: `src/gmail_toolkit/` holds `auth.py` (OAuth), `gmail_api.py`
/ `calendar_api.py` (paginated, retrying wrappers), `branding.py`,
`process_email.py` (payload → forensic Markdown), `mbox_parser.py`,
`index_db.py`, `viewer.py` + `templates/`, `forensics/`
(classification, tracking), and `cli/` (one Typer module per command
group, registered in `cli/main.py`; `serve` is a top-level command).
To add a command: new module under `cli/`, register it in `main.py`,
keep API calls in the wrapper modules, add offline tests. Line length
88 (ruff); type annotations on new public functions (mypy).

Releases: bump the version in `src/gmail_toolkit/__init__.py`,
`pyproject.toml`, and the `tests/test_cli.py` assertions together, add
a CHANGELOG entry, run the full gate, and verify from a fresh checkout
(`gmail-toolkit --version`, `--help`). Not published to PyPI;
installation is always from a checkout. Never commit `credentials/`,
`exports/`, `derived/`, `plans/`, `logs/`, or `brands.json`.

## Troubleshooting

- **"Missing client secrets file"** — `credentials/credentials.json`
  is not in the working directory; check where you run from, or set
  `GMAIL_CREDENTIALS_FILE`.
- **Calendar 403 / accessNotConfigured** — the Calendar API is not
  enabled for the Cloud project; enable it, no new sign-in needed.
- **Auth/scope error on calendar or filters after Gmail worked** —
  the stored token predates that scope; delete
  `credentials/token.json` and sign in again.
- **A brands file change has no effect** — without `--brands <file>`
  the built-ins are used, and a nonexistent `--brands` path warns and
  falls back; check for a typo.
- **A report looks truncated or misclassified** — check the cached
  `SourceFiles/*.json` payload first (classification only ever sees
  the payload), then `restore rebuild` after a fix instead of
  re-archiving.

## Docs

- [WORKFLOW.md](WORKFLOW.md) — end-to-end operating procedure
- [KNOWN_ISSUES.md](KNOWN_ISSUES.md) — recorded external failures
- [CHANGELOG.md](CHANGELOG.md) — release history
- [scripts/README.md](scripts/README.md) — standalone scripts
- [docs/workflows.md](docs/workflows.md) — CI/Dependabot inventory

## License

MIT — see [LICENSE](LICENSE).
