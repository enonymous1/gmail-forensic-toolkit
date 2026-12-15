# Gmail Forensic Toolkit

[![CI](https://github.com/enonymous1/gmail-forensic-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/enonymous1/gmail-forensic-toolkit/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](pyproject.toml)

## Description

Gmail Forensic Toolkit is a command-line tool that archives a Gmail mailbox
locally as forensic Markdown reports, classifies what it archived, and
organises it with Gmail labels — with nothing uploaded anywhere. It also
exports the Gmail label inventory as JSON and Google Calendar calendars and
events as CSV, all from the same CLI.

What it does, in one line each:

- **Scrape** a mailbox for unique senders and message counts, written to
  `exports/Contact_Directory.csv`.
- **Archive** every message from a sender as a Markdown report with YAML
  frontmatter: brand, sender, date, timezone, subject, message ID, message
  type (Email / Meeting / Notification / Draft), and scope (Direct / Group /
  Broadcast), plus tracking-pixel and redirect-link counts. The raw JSON,
  HTML, and plain-text sources are cached alongside each report, so reports
  can be rebuilt offline later. `archive recent` fetches the newest
  message(s) overall (or matching `--query`) the same way. A message
  already archived — from a Takeout import or an earlier live run — is
  skipped, not written twice; the dedup key is the RFC `Message-ID`
  header, so live and Takeout archives dedupe against each other.
  Each archived message prints the path it was saved to
  (`exports/<Brand>/<Sender>/<file>.md`, with the `.eml` beside it
  when `--save-eml` is on), and the per-run log records the same.
  A skip names the report it matched, so a wrong skip can be
  checked; `--force` archives anyway, bypassing the dedup check.
  `archive recent --label` also files each message live under its
  derived brand label (creating the label when missing), newly
  archived or already archived — a skip only skips the file
  write, not the filing; `--remove-labels` strips labels in the
  same call and needs `--label`. `--inbox-only` scopes the search
  to the inbox instead of All Mail. A labelling failure never loses
  the archive.
- **Organise** a sender's inbox messages under a hierarchical Gmail label,
  `Archive-Brands/<Brand>/<Sender>`, using `batchModify` — with `--dry-run`
  to see what would move first.
- **Batch-archive** senders from the contact directory, a few at a time,
  skipping a sender offset with `--skip`.
- **Digest** the last 24 hours (or `--days N`) of mailbox activity in a
  one-line-per-message table.
- **Restore** forensic Markdown from cached JSON payloads, without touching
  the Gmail API at all.
- **Labels** — export the whole label inventory. `labels inventory` writes
  the list response to `derived/labels/labels.json`; `labels details`
  writes one JSON file per label plus a joined file, with per-label counts.
  Each run also leaves a timestamped snapshot under
  `derived/labels/snapshots/<timestamp>/` (the file at the fixed path stays
  the latest, which is what the viewer and the filters commands read), so a
  label change can be diffed against the previous run.
  Read-only. `labels from-takeout` builds the same inventory offline from
  the imported Takeout — no API call, no OAuth — counting the Labels each
  report carries (fast from the search index, otherwise by walking the
  reports). Its IDs are the label names (Takeout carries names, not
  Gmail's opaque IDs) and unread counts are blank. Reports imported
  before 2.26.0 carry labels split naively on commas; `labels repair`
  fixes those in place (dry-run first), rewriting only the Labels
  block in each report's frontmatter. It reports progress to stderr
  every 1,000 reports (`--quiet` suppresses it), and unfolds labels
  carrying a folded-header newline (e.g. `Category Updates`) instead
  of dropping the labels after it. A failed repair prints the report
  path and the reason (the original is restored, so the report is
  left mangled, never corrupted). `--workers N` repairs in N worker
  processes (default 1 = sequential; measured ~1.3× at 4 workers on
  a 1.5-CPU box — the file writes are the floor, so more cores help
  more than more workers past them). To move to one label per brand,
  `labels cleanup --dry-run` prints the plan from the
  brand-label-review CSVs (renames, deletes, creates, and the message
  impact) without any API call; `labels cleanup` applies it. It
  deals only with labels: the messages under a deleted label keep
  the mail but lose the brand filing, and re-filing them is `messages relabel`'s job. `labels cleanup --renames-only` runs just
  the rename leg (one PATCH per label, the messages keep the label
  under its new name) — the least-damaging leg first, with no
  creates and no deletes. `labels cleanup --plan-output <file.csv>`
  writes the full plan to a CSV (one row per operation: old label,
  new label, message count) so the changes can be reviewed before
  an apply; plan CSVs live in `plans/` (git-ignored), so pass
  `--plan-output plans/<name>.csv` on future runs. With
  `--renames-only` it lists just the renames. A
  label Gmail refuses with HTTP 400 or 404 is skipped with a note
  and the run continues, so one bad label cannot abort the rest.
  Re-point the filters to the brand labels first, or new
  mail re-creates the per-sender label. Duplicate labels — the same
  brand under two spellings, e.g. `Home Depot` and `Homedepot` —
  are merged by `labels merge`: it detects the pairs from the live
  list, moves each loser label's messages to the survivor with
  `batchModify`, then deletes the loser. It defaults to the plan
  (printed, and written to CSV with `--plan-output`); only
  `--apply` executes it. The survivor is the canonical spelling
  (see Brands below), so the pair cannot re-form on the next
  relabel or archive run; a loser holding nothing is a pure delete,
  and every other empty user label is deleted in the same plan.
  Empty system labels are excluded and named in the plan — system
  labels are never deleted. Counts come from a joined details file
  (`--details`, defaulting to
  `derived/labels/details/joined_label_details.json` when it
  exists (falling back to the old `exports/` location) or a live fetch; each delete re-checks the label is
  still empty before deleting it. That binding is checked by `labels verify`: one `labels.list` call
  (1 quota unit) plus a scan of the top-level brand folders under `exports/`, printed as counts per
  class — exact matches, name drift (same normalized name, different spelling, e.g. a `Homedepot`
  folder against the live `Home Depot` label), collisions (one normalized name, several folders or
  labels), folders with no live label, and live labels with no folder — with every drift, collision,
  and orphan-folder row printed and only the first 20 orphan-label rows (the rest need `--plan-output`,
  which writes every row to a CSV: class, directory, label, normalized_key). System, `CATEGORY_*`, and
  nested (`INBOX/By Sender/*`) labels are excluded and counted in the summary, as are the reserved
  top-level folders (`labels/`, `deals/`, `filters/`, `calendar/`). Read-only — no Gmail writes, no
  file moves — and it deliberately does not compare message counts: the details file is a point-in-time
  snapshot, so counts drift legitimately after any archive run.
  The drift it finds is fixed by `labels rename-folders`: it
  recomputes the drift set from the live labels and the disk on
  every run — never from a stale CSV — and renames each drifted
  folder to its live label's spelling, so the next archive run
  files under one folder instead of splitting the brand across
  two. It defaults to the plan (printed, and written to CSV with
  `--plan-output`: directory, label, normalized_key, reports,
  frontmatter_old_brand); only `--apply` executes it. A folder
  whose destination is already a different directory is skipped
  with both folders left in place, never merged; a case-only
  rename (`GitHub` -> `Github`) is not a collision; a label
  carrying a character Windows forbids in a directory name is
  skipped as unrenamable, never sanitized. An apply re-lists the
  live labels and renames only folders still in the drift set
  with the same target spelling, so a stale plan cannot move the
  wrong thing; a failed rename reports and the run continues,
  and the exit code is non-zero when anything was skipped or
  failed at apply time. Folders are renamed only — the reports
  inside still carry the old spelling in their Brand
  frontmatter, and `labels repair` does not re-derive Brand, so
  the plan's frontmatter count shows the size of that follow-up.
  That follow-up is `labels rederive-brands`: for each report under
  `exports/`, the frontmatter `Brand:` must equal its enclosing
  brand folder's name, and where it differs only that line is
  rewritten, preserving everything else byte-for-byte (it reuses the
  frontmatter helpers `labels repair` uses). It is not `labels
  repair` (mangled Labels blocks only) and not the index-level
  `_rederive_brands` (index rows only) — this one fixes the files.
  It defaults to the plan, grouped by folder (printed, and written
  to CSV with `--plan-output`: folder, old_brand, new_brand,
  reports); only `--apply` executes it. The plan lists every
  Brand/folder mismatch it finds, not just the renamed folders, so
  review it before applying. No Gmail calls — local only. Run
  `gmail-toolkit index update` afterwards: the index stores brand
  from frontmatter. The sender-string labels the relabel never
  touched are cleaned up by `labels cleanup-senders`: it detects
  the live labels whose name is a sender's full From header — a
  quoted display name followed by an angle-bracketed address, e.g.
  `"Sweet, Becky" <BSweet@novec.com>` — and re-derives each message
  under them to the brand its own sender derives, with the relabel's
  `resolve_brand` path (the address in the label name is never
  trusted). Each message moves onto its brand label with
  `batchModify`; the label is created only when no normalized match
  exists live, so a derived `Trendsource` lands on the existing
  `TrendSource`, and the oddball is deleted once it is empty. The
  deleted topic parents are never restored. It defaults to the plan
  (printed, one row per oddball and brand, with a quota estimate,
  and written to CSV with `--plan-output`: label, target_brand,
  target_label, target_is_new, target_has_folder, messages); only
  `--apply` executes it. `--brands` takes a brands JSON file the
  way the relabel's does. An apply re-derives and acts only on
  oddballs still present with the same derivation, and re-checks a
  moved label is empty before deleting it.
  Re-filing the messages is
  `messages relabel`: it groups the deleted labels by sender
  address, lists each sender's messages (`from:{address}`) and
  applies the brand label with `batchModify` (1,000 per call),
  newest senders first. `--dry-run` prints the plan (senders,
  estimated calls and quota) without any API call; `--sender
  <address>` re-files one sender for a first run. It also checks
  recent messages against the local archive and writes the missing
  ones (`--no-archive-check` turns that off), and `--remove-labels`
  strips names from every message labelled (nothing is removed by
  default). Deal digests can be scraped before unsubscribing:
  `messages extract-deals` scans the archived reports for Slickdeals
  (both `deals@d.slickdeals.net` and `deals@da.slickdeals.net` by
  default, `--sender` for one address), parses each message's saved
  `.eml` plain-text part for deal blocks — store, title, deal price,
  list price, score, link — and writes one CSV and one JSON under
  `derived/deals/` with a timestamped name. Every row carries the
  source email's date and message id, and the same deal repeating
  across digests is one row per occurrence. The viewer's `/deals`
  page reads those snapshots (latest run by default, a picker for
  older runs) as a dense table with search, a store filter, and
  sorting — including a computed savings column — at 100 rows per
  page. Two honest limits: the
  links are Slickdeals tracking redirects, kept as-is, and the prices
  are point-in-time — a digest from last week is a price-history
  record, not a live deal. A message with no saved `.eml`, no
  plain-text part, or an unreadable `.eml` is counted and skipped,
  and a "View Deal" no deal match covers is counted as unparsed, so
  a digest that changed shape shows up instead of silently losing
  deals. Local only — no Gmail API calls.
- **Filters** — export the Gmail filter list. `filters list` writes the
  live response to `exports/filters/filters.json`; each entry carries a
  `criteria` object (from, to, subject, query, ...) and an `action`
  object (add/remove label IDs, forward to). Read-only — it never
  creates or changes a filter, and filters are account settings, not
  messages, so they are not in a Takeout. Reading them needs the
  `gmail.settings.basic` scope (there is no read-only filters scope);
  delete `credentials/token.json` once so the next run re-authorizes
  with it. The viewer's Filters page shows the list with each filter's
  label IDs resolved to names via the label inventory. The live list
  works but returns only a subset of the account's filters for some
  accounts (346 of 999 — see KNOWN_ISSUES.md), so the complete list
  comes from the web UI's own export: `filters import <file.xml>`
  reads Gmail's `mailFilters.xml` directly, and `filters import
  <file.md>` reads the Filters page saved as a Markdown table. Either
  builds the same JSON, so the viewer page works from that snapshot
  instead. `filters export <file.md|file.json>` writes the same
  filters as Gmail's own import XML (`mailFilters.xml`, Atom feed
  with Google Apps properties), the format the web UI's "Import
  filters" accepts — the Gmail API does not speak it at all, so the
  XML is the only way to make a filter set restorable after a bulk
  delete. Import creates new filters and
  auto-creates the labels they name. The XML uses label names; a live
  filter's opaque label IDs are resolved via the labels inventory
  (`derived/labels/labels.json`, falling back to the old `exports/`
  location) when it exists, and an ID that cannot
  be resolved is skipped with a warning rather than written as a
  wrongly-named label. `filters consolidate` is the one filters
  command that changes filters: it merges per-sender filters into
  one filter per domain (a filter whose criteria is the bare
  domain — Gmail's `from:` matches any address at the domain).
  Plan-first (`--plan-output plans/consolidate-plan.csv`, only
  `--apply` executes); a domain consolidates only when its filters
  agree on one label value (compared normalized) and agree on
  every action except never-spam, which is unioned, and the plan
  lists exactly which members gain the label and/or never-spam.
  Domains that disagree on the label are skipped whole, filters
  with extra criteria or a non-single-address `from` are left
  untouched, and the apply deletes each domain's old filters
  before creating its replacement (the account caps at 1,000
  filters) and verifies it live. Plan from a fresh web-UI export
  with `--from-xml mailFilters.xml`: the live list only ever
  returns part of the account's filters, so the export is the
  grouping source and the live list supplies the filter IDs —
  members are matched by from-address plus action, unmatched
  members are reported (the `unmatched` CSV column) and never
  deleted, and `--apply` needs the same file. A domain that
  already has a domain filter is cleaned up instead of skipped
  (plan status `cleanup`, deletes only): stragglers the domain
  filter covers are deleted, a straggler with a different label
  is kept, the domain filter itself is never deleted. Created
  filters apply to new mail only.
- **Calendar** — export Google Calendar data as CSV. `calendar calendars`
  lists every calendar, `calendar upcoming` exports the next events on one
  calendar, and `calendar events --all` exports every event of every
  calendar. Read-only (`calendar.readonly`).

<!-- VISUAL 1 — demo GIF. Capture a real terminal session (see the review's
Visual Asset Strategy) and save it as docs/assets/demo.gif, then replace
this comment with: ![Demo: labels inventory and calendar upcoming](docs/assets/demo.gif)
Do not ship a faked or stock GIF here. -->

## Prerequisites

- Python 3.10 or newer, plus `pip` and `git`.
- A Google account with a mailbox and calendars you are allowed to export.
- A Google Cloud project with the **Gmail API** enabled. For the calendar
  commands, enable the **Google Calendar API** as well.
- An OAuth2 credential of type **Desktop application** for that project
  (see Installation). If the project's OAuth consent screen is still in
  testing mode, add your own account as a test user; Google shows an
  unverified-app warning for other accounts until the app is verified.
- No Google Workspace admin access is needed. The tool only ever touches
  the signed-in user's own mailbox and calendars.

## Installation

```bash
git clone https://github.com/enonymous1/gmail-forensic-toolkit.git
cd gmail-forensic-toolkit
python -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e .
```

This installs the `gmail-toolkit` command. `python -m gmail_toolkit` works
the same way. Check the install with:

```bash
gmail-toolkit --help
gmail-toolkit --version
```

### Gmail setup (one time)

1. In [Google Cloud Console](https://console.cloud.google.com/), create a
   project and enable the Gmail API (and the Google Calendar API if you
   want the calendar commands).
2. Create an OAuth2 credential of type **Desktop application** and download
   it as JSON.
3. Place it at `credentials/credentials.json` in the directory you run the
   CLI from. That directory is git-ignored; never commit it.
4. Run any command. A browser window opens for the first sign-in, and the
   token is saved to `credentials/token.json` (written with `0600`
   permissions on POSIX systems; on Windows, POSIX permission bits do
   not apply, so the file inherits the parent folder's ACLs instead).
   Delete that file to re-authenticate.

Override the locations with `GMAIL_CREDENTIALS_FILE` and
`GMAIL_TOKEN_FILE`. Gmail and Calendar share the one token file: a token
granted before the calendar commands existed does not carry the Calendar
scope, so delete `credentials/token.json` and sign in again the first time
you run a `calendar` command. A token granted before 2.28.0 likewise does
not carry the `gmail.settings.basic` scope, so delete it once before the
first `filters list`.

### Multiple accounts

One working directory per account — no code change, and no second copy
of the code. Everything is relative to the directory you run the CLI
from: `credentials/` (sign-in) and `exports/` (reports, index, tags,
labels, filters) each belong to that folder, so a second account is
just a second folder. The installed package and venv are shared.

```powershell
mkdir D:\Code\gmail-account-2\credentials
# Copy the same credentials.json (the Google Cloud app identity, not
# the user) — the token is per-account and is created when you sign
# in as the second account.
copy D:\Code\gmail-forensic-toolkit\credentials\credentials.json D:\Code\gmail-account-2\credentials\
cd D:\Code\gmail-account-2
D:\Code\gmail-forensic-toolkit\.venv\Scripts\Activate.ps1
gmail-toolkit labels inventory
gmail-toolkit mbox import D:\path\to\account2-takeout.mbox
```

The viewer defaults to port 5000, so give the second account a different
port (`gmail-toolkit serve --port 5001`) if you want both open at once.
If the requested port is already in use, serve picks a free port
instead of failing to start (and prints which one); `--port 0` picks
a free port outright. Labels, filters, and tags are account-specific, so keeping the archives
apart is deliberate — there is no cross-account search or merged view.
A built-in `--account` flag would only earn its keep at many accounts.

### Scopes

The tool requests four scopes, and a stored token only carries the scopes
granted when it was created — delete `credentials/token.json` if you change
them:

| Scope | Used for |
|---|---|
| `gmail.readonly` | Reading messages for scrape, archive, and digest |
| `gmail.labels` | Creating the `Archive-Brands/...` labels, and listing labels |
| `gmail.modify` | Removing `INBOX` when organising |
| `calendar.readonly` | Calendar commands only |

Read-only commands never modify anything. Only `organize` changes labels,
and only after you have seen its `--dry-run` output. The label and
calendar commands only read.

## Usage

For the end-to-end path — Takeout in, review, plan, apply to the live
inbox — see [WORKFLOW.md](WORKFLOW.md). Server-side failures and other
open issues are recorded in [KNOWN_ISSUES.md](KNOWN_ISSUES.md).

Commands are grouped: `gmail-toolkit <group> <command>`. Run
`gmail-toolkit <group> --help` for every option.

```bash
# Discover senders (writes exports/Contact_Directory.csv)
gmail-toolkit scrape discovery --max-results 500

# Archive one sender (exports/<Brand>/<Sender>/)
gmail-toolkit archive contact sender@example.com --limit 100

# Archive the newest message overall (or --query "in:inbox" for the
# newest matching a search); already-archived messages are skipped
gmail-toolkit archive recent --limit 1 --save-eml

# Import a Google Takeout .mbox file instead (same exports layout,
# offline, no Gmail API call or OAuth)
gmail-toolkit mbox import ~/Takeout/Mail/"All Mail.mbox" --limit 1000

# Or point at the Takeout folder (or the .zip) and let it find the .mbox
gmail-toolkit mbox import ~/Takeout --limit 1000

# Scope a large Takeout before importing it (both write nothing)
gmail-toolkit mbox preview ~/Takeout/Mail/"All Mail.mbox"
gmail-toolkit mbox import ~/Takeout/Mail/"All Mail.mbox" --dry-run

# Import with a journal, then prove it completed
gmail-toolkit mbox import ~/Takeout/Mail/"All Mail.mbox" --log import.jsonl
gmail-toolkit mbox verify ~/Takeout/Mail/"All Mail.mbox"

# Import with attachment bytes extracted beside each report
gmail-toolkit mbox import ~/Takeout/Mail/"All Mail.mbox" --extract-attachments

# Import keeping each message's raw bytes beside its report
gmail-toolkit mbox import ~/Takeout/Mail/"All Mail.mbox" --save-eml

# See what organising would do, then do it
gmail-toolkit organize labels sender@example.com --dry-run
gmail-toolkit organize labels sender@example.com

# Organise the whole analysed structure: build a plan, review/edit it,
# then apply it to the live inbox
gmail-toolkit organize plan --exports-dir exports --output organize-plan.json
gmail-toolkit organize apply organize-plan.json --dry-run
gmail-toolkit organize apply organize-plan.json --log organize-apply.jsonl

# Batch-archive the top 10 senders from the contact directory
gmail-toolkit batch process --batch-size 10 --skip 0 --limit 100

# Last 24 hours of activity (use --days N for a longer window)
gmail-toolkit digest summarize --days 1 --limit 20

# Rebuild reports from cached JSON, offline
gmail-toolkit restore rebuild exports

# Label inventory (read-only)
gmail-toolkit labels inventory
gmail-toolkit labels details
# Offline, from the imported Takeout only — no API call. System
# labels are typed correctly: Takeout's display names ("Category
# Promotions", "Inbox") map to the API's system IDs, so they come out
# "system" instead of "user".
gmail-toolkit labels from-takeout
# Repair pre-2.26.0 imports whose labels were split naively on commas
# (dry-run first, then index update to load the corrected labels):
gmail-toolkit labels repair --dry-run
gmail-toolkit labels repair
# Faster on a multi-core box (processes, not threads — the GIL means
# threads would not help); a pool that cannot start falls back to
# sequential. A failed repair prints the report path and the reason.
gmail-toolkit labels repair --workers 4

# Filter list (read-only; live only — filters are account settings, not
# messages, so they are not in a Takeout. Delete credentials/token.json
# once so the next run re-authorizes with the gmail.settings.basic scope.
# If the live list 503s for the account, save the Gmail web UI Filters
# page as a Markdown table and import that instead):
gmail-toolkit filters list
# gmail-toolkit filters import filters.md
gmail-toolkit index update

# Calendar exports (read-only; delete credentials/token.json first if your
# stored token predates the Calendar scope)
gmail-toolkit calendar calendars
gmail-toolkit calendar upcoming --max-results 10
gmail-toolkit calendar events --all

# Browse exports in a browser (read-only, localhost only)
# Follows your system light/dark setting; the theme icon in the nav
# overrides it (Light / Dark / Auto, remembered per browser).
# The home page links the sender and brand counts to review pages
# (/senders, /brands) listing every unique sender/brand with its
# report count, most first; each row links to its reports, and the
# reports page filters by sender (?sender=) as well as by brand.
# A dates page (/dates) lists every day with its report count,
# newest first (undated reports last); each row links to that day's
# reports (?date=YYYY-MM-DD, a UTC day from the message instant).
# The per-day aggregation is the data a timeline view would build on.
# The reports page has four filter dropdowns — brand, sender, date,
# label — and they cascade: each one lists only the values that are
# still selectable given the other active filters, so picking a brand
# narrows the dates, senders, and labels to that brand's. The label
# filter matches one exact Gmail label per message (?label=).
# A report page shows the original HTML of the message as it looked
# (an "Original HTML" section, opened in a modal dialog) when the
# import saved the .eml (--save-eml): the viewer parses that one
# message, takes its first HTML part exactly as the importer computed
# it, resolves embedded (cid:) images to data: URIs so they display,
# and replaces anything that still cannot display — an external image
# (blocked by the policy) or a cid: with no matching part — with a
# greyed-out box sized from the image's own width/height, carrying its
# alt text, so the layout still reads. It serves the result with a
# Content-Security-Policy that blocks every external load, so no
# tracking pixel fires and nothing can run or navigate the viewer.
# Reports without a saved .eml say so instead of a preview. On the
# reports page the inspector opens the same preview in its own modal
# from the "Original HTML" button. The home page reads its counts
# from a summary the index build/update caches, so it loads in
# milliseconds even at 300k reports; an index built before the
# summary computes the counts live until its next update.
# Click a column header to sort: on /reports the sort runs
# server-side across the whole index (date, brand, sender, subject,
# type, scope; the arrow shows the direction, the pager keeps it),
# and on the labels, senders, brands, dates, filters, and calendar tables
# it sorts in the browser, with count columns sorting numerically.
gmail-toolkit serve
gmail-toolkit serve --exports-dir exports --port 5000

# Search index (SQLite, derived from exports/ — see below)
gmail-toolkit index build
gmail-toolkit index search budgets --brand Example
gmail-toolkit index stats
gmail-toolkit index update
```

### Where exports land

Two roots sit side by side in the working directory. `exports/` is
the message archive; `derived/` holds the small aggregates a human
wants to find, so they are not buried among ~1,900 brand folders:

```
exports/                 # message archive (per-brand reports)
  <Brand>/<Sender>/      # forensic Markdown + .eml per message
  index.db               # search index (derived cache, stays here)
  tags.db                # tags sidecar (stays here)
  filters/               # filter inventory + import XML (stays here)
  calendar/              # calendar exports (stays here)
derived/                 # derived outputs
  labels/                # labels.json, details/, snapshots/
  deals/                 # <sender>-deals-<timestamp>.csv + .json
```

Exports always land under `./exports` in the working directory, but the
override flag differs by command:

| Command | Default output | Override |
|---|---|---|
| `scrape discovery` | `exports/Contact_Directory.csv` | `--output` |
| `archive contact`, `archive recent`, `batch process` | `exports/<Brand>/<Sender>/` | `--exports-dir` |
| `mbox import` | `exports/<Brand>/<Sender>/` | `--exports-dir` |
| `messages extract-deals` | `derived/deals/<sender>-deals-<timestamp>.csv` + `.json` | `--exports-dir`, `--derived-dir` |
| `labels inventory` | `derived/labels/labels.json` | `--output`, `--derived-dir` |
| `labels details` | `derived/labels/details/` | `--output-dir`, `--derived-dir` |
| `labels from-takeout` | `derived/labels/labels.json` | `--output`, `--exports-dir`, `--derived-dir` |
| `filters list` | `exports/filters/filters.json` | `--output` |
| `calendar calendars` | `exports/calendar/calendars.csv` | `--output` |
| `calendar upcoming` | `exports/calendar/events/<calendar-id>/events.csv` | `--output` |
| `calendar events` | `exports/calendar/events/<calendar-id>/events.csv` | `--output-dir` |
| `digest summarize` | Prints to the terminal only | — |

Before 2.61.0 the aggregates lived under `exports/labels/` and
`exports/deals/`. `exports migrate` moves them to their new home:
it prints the plan (and writes it to CSV with `--plan-output`) and
only `--apply` executes it — copy, verify by size, then delete the
source. A destination file is never overwritten (a collision is
skipped and both copies stay), and the old directories come down
only when nothing is left in them. Until you migrate, every reader
checks `derived/` first and falls back to the old `exports/`
location with a log note, so nothing breaks. `index.db` and
`tags.db` stay under `exports/`; they are not part of the move.

Two messages with the same timestamp and subject get a numeric suffix
instead of overwriting each other.

### mbox import

`gmail-toolkit mbox import <file.mbox>` is the offline counterpart to
`archive contact`: it parses a Google Takeout archive with the
standard-library `mailbox` module (streaming, so multi-gigabyte files
are never loaded wholesale) and writes the same forensic Markdown
reports into the same layout, so `gmail-toolkit serve` browses them
without knowing which source produced them. No Gmail API call, no
OAuth. The path may also be a directory (scanned recursively for
`.mbox` files and for Takeout `.zip` files holding `.mbox` entries)
or a Takeout `.zip` itself, so `mbox import ~/Takeout` works straight
from the download folder; with several matches you choose one at a
prompt when stdin is a terminal, and the command fails listing the
matches otherwise. A `.mbox` inside a zip is extracted to a
temporary directory for the run, and imported reports record the
source as the path given, or `zip!entry` for an entry. Long runs
report progress to stderr (the resolved source and size first, zip
extraction with its size and progress every 256 MB, and the scan
every 1,000 messages), so a large Takeout never looks frozen; the
final summary stays on stdout. Duplicates are
skipped by Message-ID header, including messages
already imported by an earlier run, and messages without a Message-ID
get a deterministic `mbox-<hash>` id so re-runs dedupe them too. A
malformed message is counted and skipped, never fatal. Labels come
from each message's `X-Gmail-Labels` header, parsed as one CSV record
— Gmail quotes a label containing a comma or a double-quote, so a
plain split on commas used to break sender-style labels into
fragments. Attachment
bytes are never extracted; only filename, type, and size are recorded
in the report. No `SourceFiles/` cache is written: the `.mbox` file
itself is the source of truth, so re-importing is the rebuild path and
`restore rebuild` does not apply to mbox imports. For a large archive,
`gmail-toolkit mbox import archive.mbox --parallel 4` splits the file
at message boundaries and imports the chunks in four processes, then
merges the reports (measured 1.8x on 4 cores for an HTML-heavy import;
the split and merge are sequential, so it is less than the worker
count). A failed parallel run leaves the chunks for a retry with
`--resume`; the combined counts are per-chunk sums, and the summary
also prints the merged unique report count.

Before committing to a large Takeout, scope it first; both commands
write nothing, not even the exports directory:

- `gmail-toolkit mbox preview <file.mbox>` streams the file once and
  reports message count, date span (UTC), top senders, how many
  messages lack a Message-ID or a parseable date, the error rate, and
  how many messages would be new versus duplicates against the
  existing exports. The scan is shallow by default (headers and MIME
  structure only), so it runs about twice as fast as a full parse on
  a large file; raw sizes are estimated from the `.mbox` file size
  (labelled in the output) and messages without a Message-ID are
  reported as unchecked rather than new/duplicate. `preview --full`
  parses every message for exact sizes and fallback ids. `--limit N`
  previews just the first N messages.
- `gmail-toolkit mbox import <file.mbox> --dry-run` runs the full
  import logic with writes disabled, reporting per-sender counts of
  what would be imported, skipped as duplicates, or skipped as
  errors. Add `--quiet` to a real import to print only the summary
  instead of one line per message.
- Every real import writes a checkpoint (`import-checkpoint-
  <hash>.json` in the exports dir) every 1,000 messages, deleted
  when the run reads the whole file. If a run is interrupted,
  `gmail-toolkit mbox import <file.mbox> --resume` continues from
  it, skipping already-processed messages without re-fetching or
  re-parsing them (measured: a retry after 6,000 of 10,000 messages
  took 9.0 s instead of ~21 s for a full re-read). The checkpoint is
  only trusted when the .mbox is unchanged, and resume assumes the
  exports dir is untouched since the interrupted run — a report
  deleted meanwhile is not re-created (re-run without `--resume` to
  rebuild it). Imports from a Takeout .zip cannot be resumed:
  extract the .mbox first. `--resume` cannot be combined with
  `--dry-run` or `--limit`.

After an import, prove it completed instead of trusting the summary
that scrolled by:

- `gmail-toolkit mbox import <file.mbox> --log import.jsonl` appends
  one JSON record per message outcome (imported, duplicate, or error
  with the error text, plus report path and a full-body hash) and a
  summary record, so errors and skips survive the terminal.
- `gmail-toolkit mbox verify <file.mbox>` re-streams the file and
  reconciles it against the exports, writing nothing. It reports how
  many messages already have a report, how many are in-file
  duplicates, and the actionable remainder: Message-IDs in the file
  with no report, with sender and subject for each. It also flags
  collisions — same id, different body — which plain dedupe cannot
  see, including two distinct messages without a Message-ID that
  collided on one fallback id. Re-running an import is already safe
  (dedupe skips what is imported, writes are atomic), and
  `--resume` skips re-reading what a checkpoint already covered;
  verify is what tells you it finished. Use the
  same `--brands` for verify as for the import, since brand
  resolution decides which directory a report lives in.

Imported reports carry the metadata the source message carried, in
frontmatter: recipients (To, Cc), Gmail labels (label names from
`X-Gmail-Labels` for Takeout imports; label IDs for API archives),
threading headers (In-Reply-To, References, Reply-To),
Authentication-Results, the source Takeout file, and attachment names
with type and size. Attachment bytes are extracted only when asked:

- `gmail-toolkit mbox import <file.mbox> --extract-attachments`
  writes each newly imported message's attachments beside its report
  in a `<stem>.attachments` directory (for example
  `exports/Individual/sender_at_example_com/2026-07-21_1003_With
  attachment.attachments/report.pdf`), using atomic writes, with the
  relative paths recorded in frontmatter (`AttachmentPaths`) and in
  the index. Filenames from messages are treated as untrusted:
  directory components are stripped, illegal characters removed,
  Windows-reserved stems prefixed, and same-name attachments in one
  message get numeric suffixes, so an extracted file always lands
  inside its own directory. A failed message leaves no orphaned
  files behind. Extraction is off by default, because attachments
  can carry malware and a large Takeout can hold gigabytes of them;
  run `mbox preview` first — it reports total attachment files and
  bytes — to size the job. Re-importing does not backfill
  attachments for messages already imported without the flag; delete
  the report and re-import to extract for one of those. Extracted
  attachments are never mistaken for reports: the index and the
  viewer skip `*.attachments` directories, so even a `.md`
  attachment is not listed or indexed as a report.

### Raw .eml archive

Reports are the store, but they are not the raw message: the plain
body is dropped when HTML exists, and the API payload cache is
Google's parsed representation, not the original bytes. With
`--save-eml`, each newly imported or archived message's raw bytes are
saved beside its report as `<stem>.eml`, with the filename and
SHA-256 recorded in frontmatter (`RawFile`, `RawSha256`), in the
import journal, and in the index (schema version 4: `eml_path`,
`eml_sha256`, `eml_bytes`):

```bash
gmail-toolkit mbox import ~/Takeout/Mail/"All Mail.mbox" --save-eml
gmail-toolkit archive contact sender@example.com --save-eml
gmail-toolkit batch process --save-eml
```

It is opt-in and off by default: a Takeout import duplicates the
`.mbox` on disk (roughly 1x its size), and a live archive doubles
the messages.get calls for the run (one extra batched `format=raw`
fetch, in the same order as the full fetch). `mbox preview` reports
the total raw size before you commit, and `mbox verify` checks every
saved `.eml` exists and its hash matches the frontmatter. `restore
rebuild` preserves a report's `RawFile` link when the `.eml` is
still beside it.

Two honest limits. The Takeout `.eml` is the message re-serialized
from the parsed mailbox object, not a byte-exact slice of the `.mbox`
(no `From ` separator line); the recorded hash is of the bytes
actually written, so verify is self-consistent either way. And it
covers newly imported or archived messages only: messages already in
`exports/` get no `.eml` from a re-run (re-imports skip them as
duplicates, re-archives would write duplicate reports), so backfill
is a separate step, not part of this release. The viewer does not
serve `.eml` files yet; they are files on disk beside their reports.

### Brands

A brand comes from the sender's domain. An explicit brands file
(JSON, domain -> brand) wins; otherwise the brand is derived from
the registrable domain (`slickdeals.net` -> `Slickdeals`,
`em.target.com` -> `Target`), and generic/free-mail domains stay
`Individual` — a personal correspondent's brand is the person, not
their mail provider. For a sending-infrastructure domain (Mailchimp,
SendGrid, Intercom, Facebook's mail agent, and the other services in
the built-in list), the domain is the sending service, not the
sender, so the brand is derived from the sender's display name
instead (`Acme Corp <bounce@12345.m-sender-sib.com>` -> `Acme
Corp`); a no-reply or role name falls back to the domain, and an
explicit mapping still wins. The five built-in defaults are Google,
Microsoft, GitHub, Apple, and Amazon. The built-ins also pin the
canonical spelling of brands that once lived under two spellings
on the account (`homedepot.com` -> `Home Depot`, `pizzahut.com`
-> `Pizza Hut`, and 32 more): a brand's two forms — the display
name as written, the bare domain title-cased — resolve to the
survivor, so a merged pair cannot re-form. The pins cover the
bare-domain form; the canonical table consulted after resolving
covers the rest (a display name in the squashed form from a
sending-infrastructure domain, and a brands file that still maps
the domain to the squashed form — a file generated by `brands
suggest` derives the squashed name). A mapping still decides
*which* brand a sender belongs to; the table only fixes how that
brand is spelled. The derivation applies at
import/archive time (the report's frontmatter Brand and its
directory), at `organize plan` time (the label path), and at
index time: `index build` derives it for every report, and
`index update` derives it for new or changed reports and
re-derives it for rows stored as empty or `Individual` — so after
`brands suggest` regenerates `brands.json`, `index update
--brands brands.json` applies the new mapping to the stored
brands without moving any files or rebuilding the whole index.
Pass a brands file with `--brands` on any of those commands.

To glean a brands file from the archive itself, instead of writing
one by hand:

```bash
gmail-toolkit brands suggest
```

It counts messages per sender domain in the index, derives a brand
for each domain the current mapping does not already cover, and
writes the suggestions to `brands.json` (override with `--output`).
Review it, edit the names you dislike, and use it with `--brands`.
Generic domains are never suggested, and neither are
sending-infrastructure domains — for those the brand varies by
sender, so they do not belong in a domain -> brand file.

### Organising the live inbox from a plan

The Takeout analysis defines the structure; the live inbox is where it
gets applied, with the sender as the join key.
`gmail-toolkit organize plan` scans the reports under `exports/` and
writes a JSON plan: one entry per sender (email, brand, label path,
report count), sorted by email. Brands resolve from the *current*
brands file, not from the reports' frontmatter, so editing the brands
file after analysis reshapes the plan; `--min-count N` leaves out
small senders. Review and edit the plan file by hand — rename a
branch, merge two brands, drop a sender — then apply it:

```bash
gmail-toolkit organize apply organize-plan.json --dry-run
gmail-toolkit organize apply organize-plan.json --log organize-apply.jsonl
```

Apply lists labels once, creates any missing ones, then moves each
sender's inbox messages under its planned label with one batchModify
per sender. It removes `INBOX` by default (`--keep-inbox` tags
without archiving), takes a per-sender `--limit`, and appends one JSON
record per entry plus a summary record with `--log`. A failing entry
is recorded and skipped, never fatal to the rest of the plan.
Re-running apply is safe: already-moved messages no longer match
`in:inbox`, so they are found zero times.

Two things to know before applying a big plan. First, the live inbox
is queried per sender at apply time, so messages that arrived after
the Takeout are covered and messages deleted or archived since are
skipped — plan counts from the Takeout will not match live counts
exactly, which is what the dry run is for. Second, the label budget:
Gmail allows up to 5,000 labels, but Google recommends 500 or fewer
including nested labels, because more than that slows the account
down, and every nested label counts separately. A per-sender plan
with thousands of senders fits the hard cap but passes the
recommended number; use `--min-count` or a brand-level plan to stay
inside it. Restoring Takeout labels message-by-message (the same
message gets the same labels it had) is deliberately not part of
this: it needs one Message-ID search per message, which is
prohibitively slow on a large mailbox. Sender-level organisation is
the practical path.

### Structured indicators

Every imported message's structured indicators are extracted
(stdlib-only, no new dependency) from its bodies, headers, and
attachment bytes, and recorded in the report frontmatter
(`Urls`, `Domains`, `IPs`, `AttachmentSha256`) and in the journal's
per-attachment records:

- **Urls**: unique `http`/`https` URLs — bare URLs in plain text,
  `href`/`src` attributes in the HTML body, and header URLs
  (`List-Unsubscribe` and friends). Trailing punctuation is
  stripped, except a closer with a matching opener (balanced parens
  in a path survive); `mailto:` and relative links are not web
  indicators.
- **Domains**: the lowercased hosts of those URLs (port stripped,
  `www.` kept — the exact host is the evidence).
- **IPs**: IPv4 literals and bracketed IPv6 from the Received chain,
  the plain body, and the HTML body, validated with `ipaddress`
  (so `999.1.1.1` is dropped, but a genuine-looking `1.2.3.4` that
  is really a version number is kept when it validates — extraction
  is recall-oriented, and the index lets you filter).
- **AttachmentSha256**: one `name (sha256: <hex>)` per attachment,
  over the decoded bytes the parser already holds.

The index reads them into schema v5, and `index search` pivots on
them:

```bash
gmail-toolkit index search --domain evil.example.org
gmail-toolkit index search --ip 203.0.113.7
gmail-toolkit index search --url https://example.com/reset?token=abc
gmail-toolkit index search --hash e5c62df5dab5c87b6a015ef3d43597074d1eec433b15f51aec63b8582d0e4ab4
gmail-toolkit index search budgets --domain evil.example.org
```

Each filter matches one exact value (a hash prefix also matches);
with no search terms the filters pivot on their own, most recent
first. `restore rebuild` preserves a report's indicator lists.
Not covered yet: the live API archive path, URLs in a second or
later HTML part, and unbracketed IPv6.

### Search index (SQLite)

`gmail-toolkit index build` scans `exports/` into a SQLite database at
`exports/index.db` (override with `--db`), with an FTS5 table over
brand, sender, subject, and body. A build reports progress to stderr —
the total up front, then every 1,000 reports with a percentage — so a
long build never sits silent; `index update` reports the same way over
the reports it actually has to re-parse, and `--quiet` suppresses it
on both. A report whose frontmatter Brand is empty or the
`Individual` fallback gets its brand derived from the sender at
index time (see Brands), so the brand filter improves for reports
imported before the derivation existed; pass `--brands <file>` to use
a brands file instead of the built-ins. Frontmatter is parsed with PyYAML's C loader when libyaml is
present (the normal case, including the Windows wheels), falling back
to the pure-Python loader otherwise — the index it builds is identical
either way. With `--workers N`, report parsing runs in N processes
while one process writes (SQLite has a single writer); measured ~1.2×
with 4 workers on small reports, less when bodies are large, since the
write side dominates. The database is committed every 1,000 reports,
so a build killed part-way leaves a valid partial index — run
`index update` to complete it. The search index is an external-content
FTS5 table: a build writes the messages and rebuilds the index once at
the end (several times faster than one search insert per message), and
`index update` rebuilds it when anything changed — or when a previous
build was interrupted mid-rebuild. `index search <terms>` searches it
(terms are ANDed; FTS operators in the query are dropped, not
interpreted), with `--brand`, `--sender`, `--domain`, `--ip`, `--url`,
`--hash`, `--tag`, `--participant`, `--label`, and `--limit` filters.
`index search --participant alice@example.com` finds every message
involving that address in any role (from, to, cc — Bcc is not in the
reports, so it is not in the table). `index search --label INBOX`
finds every message carrying that Gmail label (exact label, ASCII
case-insensitive, so `inbox` matches `INBOX`). `index stats` prints
totals and breakdowns: by brand, type, and scope, top senders, top
domains and top IPs with unique counts for both, tracking totals,
and the date
span. `index update` refreshes the database incrementally after
archiving or importing more reports; with no database yet it is a full
build.

The index is a derived cache, not a store. `exports/` remains the only
source of truth: each message row records its report's mtime and size,
and an update re-scans the directory listing and re-parses only files
that are new, changed, or gone. Deleting `index.db` is always a valid
recovery. Nothing in the toolkit writes to the database at
archive/import time, so there is exactly one writer and one reader
direction (files into database). Schema version 2 adds per-message
columns for the metadata reports now carry: recipients (To, Cc),
labels, attachment count and names, the import source file, and
threading and authentication headers. Version 3 adds
`attachment_paths`, the relative paths of extracted attachments. A
database from an older schema is
detected as a schema mismatch and fully rebuilt on the next update.
The `labels` table still holds the inventory; per-message membership
now lives on each message row, though search does not filter by label
yet. Version 4 adds `eml_path`, `eml_sha256`, and `eml_bytes` for
saved raw messages (see below). Version 5 adds `urls`, `domains`,
`ips`, and `attachment_sha256` for structured indicators (see above).
Version 6 adds a `participants` table (bare address + role per
message, from/to/cc only) and a `date_utc` epoch column, so
filter-only searches order by true instant instead of wall-clock
string. The viewer reads from this index when it exists (see below).

### Tags (non-destructive annotations)

Tags are the investigator's workspace — "Relevant", "Privileged",
"Reviewed", "Follow-up" — and they never touch the evidence: the
report files, the `.mbox`, and `index.db` are all read-only as far
as tagging is concerned. They live in a sidecar database,
`exports/tags.db`, keyed by report path, so an index rebuild (which
deletes and recreates `index.db`) cannot wipe them, and deleting the
index loses nothing the investigator added.

```bash
gmail-toolkit tags add Example/sender_at_example_com/2026-07-21_1000_Subject.md Relevant
gmail-toolkit tags show Example/sender_at_example_com/2026-07-21_1000_Subject.md
gmail-toolkit tags list
gmail-toolkit tags list --tag Relevant
gmail-toolkit tags remove Example/sender_at_example_com/2026-07-21_1000_Subject.md Relevant
gmail-toolkit index search --tag Relevant
gmail-toolkit index search budgets --tag Relevant
```

Tagging is idempotent (adding a tag that is already there, or
removing one that is not, reports the fact and exits 0), tags
compare case-insensitively, and a report must exist under the
exports directory to be tagged. `index search --tag` joins the
sidecar with `ATTACH`; with no tags database it matches nothing
and creates no file. Not covered: tags in the viewer, tag stats in
`index stats`, bulk tagging (a shell loop over `tags add` does it
for now).

### Local viewer (read-only)

`gmail-toolkit serve` starts a browser view over `./exports` (or
`--exports-dir`) at `http://127.0.0.1:5000` (`--port` to change it;
if that port is taken, serve picks a free one instead of failing,
and `--port 0` picks a free port outright).
Routes: home counts, `/reports` with search and brand filter, one
report rendered as HTML plus a raw-Markdown view, `/senders`,
`/brands`, and `/dates` for per-sender, per-brand, and per-day
report counts, `/labels` for the label inventory, `/filters` for
the exported filter list, `/deals` for the Slickdeals snapshots
(snapshot picker, search, store filter, sort including computed
savings, 100 rows per page), and `/calendar` for calendars and
exported events.
It follows your system light/dark setting; the theme icon in the
nav overrides it (Light / Dark / Auto, remembered per browser).

`/reports` is a three-pane workspace: a sidebar with the search and
brand filter plus a brand list with report counts, a dense grid of
the current page (100 rows, newest first, sticky headers), and an
inspector below it. Clicking a report loads it into the inspector
without leaving the page (the link still opens the full report page
when JavaScript is off); the divider between grid and inspector
drags to resize the split.

When `exports/index.db` exists, the viewer reads the report list
from it instead of scanning every report file: home counts and
`/reports` answer in milliseconds, and `/reports` is paginated at
100 per page (newest first, by message instant when the index has
`date_utc`). The search box is the same substring over sender,
subject, brand, and type as before. Without an index the viewer
falls back to scanning the files — correct, but slow at hundreds of
thousands of reports, and still paginated. A corrupt or otherwise
unusable index also falls back to the scan; the viewer opens the
index read-only and never creates or modifies it.

It is read-only by construction: every route is GET-only, the viewer
never imports the auth or API modules (so it cannot call Gmail or see
the OAuth token), and it only reads files already under the exports
directory — a report path that escapes that directory gets a 404. The
server binds to localhost only and there is deliberately no `--host`
flag; it uses Flask's built-in server, which is fine for a local viewer
and not a deployment target. Never put this viewer behind a public
server, and never publish real exports to a hosted site.

### Example report

Example report header, generated from a synthetic fixture message (not a
real mailbox):

```markdown
---
Brand: Example
Sender: Fictional Sender <sender@example.com>
ToolkitVersion: 2.71.1
Date: '2026-07-21 10:00:00'
Timezone: '-0400'
Subject: 'Security alert: meeting invite'
MessageID: msg-1
Type: Meeting
Scope: Direct (1:1)
To: recipient@example.com
Cc: ''
Labels:
- INBOX
InReplyTo: ''
References: ''
ReplyTo: ''
AuthenticationResults: ''
---

> [!INFO] **Forensic Classification**
> - **Brand**: Example
> - **Category**: Meeting
> - **Focus**: Direct (1:1)
> - **Timezone**: -0400
> - **Tracking**: Pixels: 1, Links: 1
---
```

<!-- VISUAL 2 — rendered report screenshot. Render the fixture report above
on GitHub (or in a Markdown preview) and save a cropped screenshot as
docs/assets/report-example.png, then replace this comment with:
![Example forensic report, rendered](docs/assets/report-example.png)
Capture from the synthetic fixture only — never a real mailbox. -->

## Configuration

Brand names for export folders and the label hierarchy come from a JSON
file mapping sender domains to brands:

```json
{
    "google.com": "Google",
    "microsoft.com": "Microsoft",
    "github.com": "GitHub",
    "apple.com": "Apple",
    "amazon.com": "Amazon"
}
```

Subdomains match their parent domain (`mail.google.com` → Google), and
unmapped senders fall back to `Individual`. Pass `--brands <file>` to
`archive`, `organize`, or `batch` to use a different file. When no file is
given, the built-in defaults above are used — they live in
`DEFAULT_BRANDS` in `src/gmail_toolkit/branding.py`; no file in this
repository is read automatically for them. A `--brands` path that does not
exist prints a warning and falls back to the built-in defaults.

## Local Development

```bash
python -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
ruff check src tests scripts
ruff format --check src tests scripts
mypy src
pytest -q
FORCE_COLOR=1 pytest -q
```

All 835 tests run offline against fake Gmail/Calendar services and synthetic
fixtures in `tests/conftest.py`; no test touches a live Google API or needs
credentials. A live Gmail/Calendar run (OAuth flow, real pagination, label
creation) is the remaining check, on your own account, after any change
that touches auth or the API wrappers. CI runs the same gates on Ubuntu,
Windows, and macOS across Python 3.10–3.13. The macOS leg is verified by
CI itself on the first run after push, not locally.

Run any command with `--verbose` before the subcommand
(`gmail-toolkit --verbose scrape ...`) to see debug logging, including
retry warnings and HTML-conversion fallbacks. Every live Gmail API
call is logged with its method name and duration
(`settings.filters.list`, `labels.patch`, ...), so a run leaves a
review record of what ran, how long each call took, and what failed.
`labels cleanup` also logs one line per label it touches — each
rename, create, and delete names the label and how long its call
took, and every skipped label logs its reason — so the log is an
audit trail of what actually changed, not just a list of calls.
Pass `--log-file <path>` before the subcommand
(`gmail-toolkit --log-file api.log labels cleanup --renames-only`)
to write that record to a file as well as stderr — the file always
gets the full DEBUG record, even without `--verbose`. Without
`--log-file`, each run writes its own file under `logs/` instead
(`logs/<command>/<timestamp>.log`, one file per run, never mixed),
and the CLI prints where it went; set `GMAIL_AUTO_LOG=0` to turn
that off. Every log file starts with a header line naming the run
(date, command, version), so even an appended `--log-file` stays
attributable. API calls retry
transient failures with backoff: a 429/5xx, and a network failure
that never produced a response (socket timeout, dropped connection,
TLS or DNS error, malformed HTTP response). A non-retryable 4xx is
raised at once. Each attempt waits up to 120 seconds for a response
(`Settings.http_timeout_seconds`): the googleapiclient default is
60s, and a large account's filters list takes ~65s to answer, so
60s fires before the response arrives and the failure looks like a
network timeout instead of the server's real answer. Page sizes, batch sizes,
and retry budgets live in one `Settings` dataclass
(`src/gmail_toolkit/settings.py`) that embedding callers can pass to the
API wrappers; the CLI uses its defaults. Quota is paced the same way:
every call books its published cost (list/get 5, label writes 5,
batchModify 50, a batch call 5 per sub-request) against a token
bucket refilled at 2,400 units/min and capped at a 250-unit burst,
so the spend is steady at ~40 units/sec instead of the whole budget
going out in a burst — a rolling 60-second cap alone let 2,375 units
out in ~7s and the server refused most of a 1,000-message fetch
(live, 2026-11-13). Google documents 6,000 units/min per user, but
live full runs tripped at ~3,000/min, so the budget sits below the
observed trip point rather than at the documented limit. The pacer
only sees this process's calls; your phone and the web UI share the
same bucket, which is why the budget sits below the limit. Set
`GMAIL_QUOTA_UNITS_PER_MINUTE` to change the budget. A quota
refusal is retried after a full 60 seconds, not the usual
doubling backoff — the minute's allowance is spent, and a retry
a second later lands in the same spent minute — and batch
fetches run 25 messages at a time, so no single batch call is a
500-unit burst. Archive runs are sliced 100 messages at a time,
so a fatal fetch error in a later slice leaves the earlier slices
already archived.

Project layout:

```text
src/gmail_toolkit/
  auth.py            OAuth: token load/refresh/grant, Gmail + Calendar services
  gmail_api.py       Paginated, retrying, batching Gmail wrappers (messages, labels, modify)
  calendar_api.py    Paginated, retrying Calendar wrappers + CSV row shapes
  services.py        Protocols for the Gmail/Calendar service shapes
  settings.py        Page/batch/retry settings dataclass
  branding.py        Domain -> brand resolution
  paths.py           Filename sanitising, collision-safe paths, atomic writes
  process_email.py   Payload parsing + forensic Markdown generation
  mbox_parser.py     Takeout .mbox parsing (adapted from mbox-explorer)
  index_db.py        SQLite + FTS5 index derived from exports/ (a cache)
  viewer.py          Read-only Flask viewer over exports/ (no auth/API imports)
  templates/         Viewer pages (server-rendered, no external assets)
  forensics/         Classifier, header/timezone parsing, tracking scanners
  cli/               One Typer module per command group, registered in main.py
                     (serve is a top-level command, not a group)
tests/               Fake services + fixtures, one file per area under test
scripts/             Standalone tools using the toolkit as a library
                     (archive_missing.py: sender backup check-and-fetch;
                     archive_missing_label.py: label backup check-and-fetch;
                     extract_cashback.py: Coupons.com cashback rows to CSV;
                     wellfound_digest.py: Wellfound digest check/archive/extract)
```

To add a command: add a Typer module under `src/gmail_toolkit/cli/`,
register it in `src/gmail_toolkit/cli/main.py` with `app.add_typer(...)`,
put the API calls in `gmail_api.py` or `calendar_api.py` (not in the CLI
module), and add offline tests against the fake services before opening a
pull request. Keep line length at 88 characters (ruff) and type annotations
on new public functions (mypy).

## Deployment

There is no hosted service to deploy: this is a local CLI, and the
deployed unit is an install on a machine, not a hosted service. The
viewer (`gmail-toolkit serve`) is a localhost-only process, not a
deployment target — do not expose it publicly or publish real exports
to a hosted site. The project is not published
to PyPI, so installation is always from a checkout (see Installation).

Release checklist for a maintainer:

1. Bump the version in both `src/gmail_toolkit/__init__.py` and
   `pyproject.toml` (they are duplicated by hand — keep them in sync).
2. Add a `CHANGELOG.md` entry describing what changed and what was
   deliberately left out.
3. Run the full gate: `ruff check src tests scripts`,
   `ruff format --check src tests scripts`, `mypy src`, `pytest -q`,
   `FORCE_COLOR=1 pytest -q`.
4. Verify from a fresh checkout in a fresh virtualenv, including
   `gmail-toolkit --version` and `gmail-toolkit --help`.
5. Tag the release in git only after the release commit is pushed, so the
   tag points at code that actually passed CI.
6. Never commit `credentials/` or `exports/` — both are git-ignored because
   they contain real mailbox content. Ship screenshots and diagrams made
   from synthetic fixtures only.

## How it works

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
    Exports --> Restore["restore rebuild<br/>(offline, from JSON)"]
    Exports --> Viewer["viewer<br/>(Flask, read-only, localhost)"]
```

- **Pagination and retries.** List calls follow every `nextPageToken`, so a
  sender with more than one page of messages is fully archived. Transient
  Gmail/Calendar errors (429 / 5xx) are retried with exponential backoff.
- **Forensic parsing.** MIME parts are walked breadth-first, the first text
  body of each type wins, duplicate headers (notably `Received`) are joined
  instead of dropped, and malformed base64 or missing dates degrade
  gracefully instead of crashing the run.
- **HTML to Markdown.** Conversion is pure Python via `markdownify` — no
  external `pandoc` binary is required, and raw HTML is never written into a
  report.
- **Classification.** Message type comes from subject keywords plus the
  Gmail `DRAFT` label; scope comes from list/bulk headers and the actual
  recipient count. Tracking detection counts 1×1 / hidden images and links
  through known redirectors.
- **Labels and Calendar.** Label listing follows every page, detail fetches
  are retried like Gmail calls and a single failed label is skipped rather
  than aborting the inventory. Calendar event listing follows every page;
  upcoming events are bounded below by the current time, and missing event
  fields degrade to empty CSV cells instead of crashing the export.

<!-- VISUAL 3 — labels terminal screenshot. Run `labels inventory` against
a throwaway account (or the fixture-based test output), crop to the table
plus the "saved to" line, save as docs/assets/labels-inventory.png, and
replace this comment with:
![Labels inventory table output](docs/assets/labels-inventory.png) -->

<!-- VISUAL 4 — calendar terminal screenshot. Run `calendar upcoming`
against a throwaway account with fictional events, crop to the event list,
save as docs/assets/calendar-upcoming.png, and replace this comment with:
![Calendar upcoming events output](docs/assets/calendar-upcoming.png) -->

## Troubleshooting

- **"Missing client secrets file"** — `credentials/credentials.json` is not
  where the CLI is running. Check the working directory, or set
  `GMAIL_CREDENTIALS_FILE` to the file's full path.
- **Calendar commands fail with 403 / accessNotConfigured** — the Google
  Calendar API is not enabled for the Cloud project. Enable it, then retry;
  no new sign-in is needed for this error.
- **Calendar commands fail with an auth/scope error after Gmail worked** —
  the stored token predates the Calendar scope. Delete
  `credentials/token.json` and sign in again.
- **A brands file change has no effect** — unless you passed `--brands
  <file>`, the built-in defaults are used (see Configuration). A
  `--brands` path that does not exist prints a warning and falls back
  to the built-ins; check the path for a typo.
- **Reports for a sender look truncated or misclassified** — check the
  cached `SourceFiles/*.json` for that message first: classification and
  tracking detection only ever see the payload, never the live mailbox.
  Rebuild offline with `restore rebuild` after a fix, instead of
  re-archiving.

## Changelog

See [CHANGELOG.md](CHANGELOG.md).

## License

MIT — see [LICENSE](LICENSE).
