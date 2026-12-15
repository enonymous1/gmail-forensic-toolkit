# Workflow: Takeout in, review, plan, apply to the live inbox

For gmail-forensic-toolkit 2.71.5. The whole loop in one place: bring a
Google Takeout in, review and analyze it offline, define an
organization structure from what you found, and apply that structure
to the live Gmail inbox. Command reference lives in
[README.md](README.md) and `--help`; this file is the order to run
them in.

## 0. Setup (once)

```bash
git clone https://github.com/enonymous1/gmail-forensic-toolkit.git
cd gmail-forensic-toolkit
python -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e .
gmail-toolkit --help
gmail-toolkit --version
```

Gmail access needs a Google Cloud project with the Gmail API enabled
(and the Google Calendar API too, if you want the calendar commands),
plus an OAuth2 credential of type **Desktop application**. Download it
as JSON and place it at `credentials/credentials.json` in the directory
you run the CLI from. That directory is git-ignored; never commit it.
The first command you run opens a browser window for sign-in and saves
the token to `credentials/token.json`. Delete that file to
re-authenticate, or if a scope is missing: a stored token only carries
the scopes granted when it was created. Override the locations with
`GMAIL_CREDENTIALS_FILE` and `GMAIL_TOKEN_FILE`.

The scopes, and what each is for: `gmail.readonly` (reading messages),
`gmail.labels` (creating and listing labels), `gmail.modify` (removing
`INBOX` when organising), `gmail.settings.basic` (reading the filter
list only — there is no read-only filters scope), `calendar.readonly`
(calendar commands only).
The commands that change Gmail — `organize`, `labels
cleanup/merge/cleanup-senders`, `messages relabel`, `filters
consolidate`, `archive recent --label` — are plan-first: print the
plan or dry run, review it, then apply explicitly. Everything else
in this guide is read-only until step 4.

Multiple accounts: one working directory per account. Everything is
relative to the directory you run the CLI from — `credentials/` and
`exports/` each belong to that folder — so a second account is just a
second folder, sharing the installed package and venv. Copy the same
`credentials.json` (the Google Cloud app identity) into the new
folder's `credentials/`; the token is per-account and is created when
you sign in as the second account. The viewer defaults to port 5000,
so give the second account a different port (`--port 5001`) if you
want both open at once; if the requested port is already in use,
serve picks a free port instead of failing to start. Labels, filters, and tags are account-specific,
so there is no cross-account search or merged view.

On macOS, do not use the system Python (3.9 — too old). Install
Python 3.10 or newer via Homebrew (`brew install python@3.12`) or the
python.org installer, and use that `python3` to make the venv;
activation is the `source .venv/bin/activate` line above. CI runs the
same gates on Ubuntu, Windows, and macOS.

## 1. Bring the Takeout in

Get the Takeout first: Google Takeout, Mail, `.mbox` format. Then
scope the file, import it, and prove the import completed. The import
is fully offline — no Gmail API call, no OAuth. Long runs are not
silent: the resolved source and size print first, zip extraction
reports its size (and progress every 256 MB), and the scan reports
every 1,000 messages, all to stderr so the summary on stdout stays
clean.

```bash
# Scope it: counts, date span, top senders, new vs duplicates, raw size.
# The path may be the .mbox file, the Takeout folder, or the .zip —
# a folder is scanned recursively for .mbox files and for .zips
# holding them, and with several matches you choose at a prompt.
# Preview is a shallow scan by default (headers and MIME structure
# only, about twice as fast as a full parse); raw sizes are estimated
# from the file size and messages without a Message-ID are reported
# unchecked. Add --full for exact sizes and fallback ids.
gmail-toolkit mbox preview ~/Takeout

# Import it, keeping each message's raw bytes beside its report,
# with a journal of every outcome. A checkpoint is written every
# 1,000 messages; if the run is interrupted, re-run it with
# --resume to continue from the checkpoint instead of re-reading
# the whole file.
gmail-toolkit mbox import ~/Takeout --save-eml --log import.jsonl

# Back-check: every message in the file should have a report,
# and every saved .eml should exist with a matching hash
gmail-toolkit mbox verify ~/Takeout
```

What lands where: one forensic Markdown report per message under
`exports/<Brand>/<Sender>/`, plus a `<stem>.eml` beside each report
when `--save-eml` is on. Each report also carries the message's
structured indicators in frontmatter (`Urls`, `Domains`, `IPs`,
`AttachmentSha256`) — URLs from bodies and headers, domains, IPs
from the Received chain, and a SHA-256 per attachment — and the
journal records each attachment's hash. Duplicates are skipped by
Message-ID
(messages without one get a deterministic `mbox-<hash>` id, so
re-runs dedupe them); a malformed message is counted and skipped,
never fatal. `--save-eml` is opt-in because it duplicates the `.mbox`
on disk (roughly 1x its size). The `.eml` is the message re-serialized
from the parsed mailbox object, not a byte-exact slice of the `.mbox`
(no `From ` separator line); the recorded hash is of the bytes
actually written, so verify is self-consistent either way. It covers
newly imported messages only — re-running does not backfill `.eml`
files for messages already imported.

Optional, at import time: `--extract-attachments` saves attachment
bytes beside each report in a `<stem>.attachments` directory (also
opt-in; attachments can carry malware and a large Takeout can hold
gigabytes of them — `mbox preview` reports total attachment files
and bytes first). Attachment filenames are treated as untrusted:
directory components are stripped, illegal characters removed,
Windows-reserved stems prefixed, and same-name attachments in one
message get numeric suffixes, so an extracted file always lands
inside its own directory; the index and viewer skip `*.attachments`
directories, so even a `.md` attachment is never listed as a report.

## 2. Review and analyze, offline

Browse the reports in the read-only local viewer (localhost only,
GET-only, no sign-in inside it), and search the SQLite index:

```bash
gmail-toolkit serve
gmail-toolkit index build
gmail-toolkit index search budgets --brand Example
gmail-toolkit index stats
```

The viewer opens at `http://127.0.0.1:5000` with home counts, a
searchable report list, per-report HTML, and the label, deals, and
calendar views. The home page's sender and brand counts link to review pages
(`/senders`, `/brands`) listing every unique sender/brand with its
report count, most first; each row links to its reports, and
`/reports` filters by sender (`?sender=`) as well as by brand. A
dates page (`/dates`) lists every day with its report count, newest
first (undated reports last); each row links to that day's reports
(`?date=YYYY-MM-DD`, a UTC day from the message instant), and the
home page shows the day count and date range. The per-day
aggregation is the data a timeline view would build on. The reports
page has four filter dropdowns — brand, sender, date, label — and
they cascade: each one lists only the values still selectable given
the other active filters, so picking a brand narrows the dates,
senders, and labels to that brand's. The label filter matches one
exact Gmail label per message (`?label=`). A report page shows the
original HTML of the message as it looked (an "Original HTML"
section, in a sandboxed iframe) when the import saved the .eml
(`--save-eml`): the viewer parses that one message, takes its first
HTML part exactly as the importer computed it, and serves it with a
Content-Security-Policy that blocks every external load, so no
tracking pixel fires and nothing can run or navigate the viewer.
Reports without a saved .eml say so instead of a preview.
Click a column header to sort: on `/reports` the sort runs
server-side across the whole index (date, brand, sender, subject,
type, scope; the arrow shows the direction, and the pager and the
search form keep it), and on the labels, senders, brands, dates, filters,
and calendar tables it sorts in the browser, with count columns
sorting numerically.
`/reports` is a three-pane workspace — sidebar with the brand
list and counts, a dense grid, and an inspector below it that loads
a clicked report without leaving the page; the divider between grid
and inspector drags to resize. It follows your system light/dark
setting, with a theme icon in the nav to override it
(Light / Dark / Auto). The index (`exports/index.db`) is a derived
cache over the reports — brand, sender, subject, body, recipients, Takeout labels,
threading and authentication headers, attachment info, the `.eml`
catalog, and the structured indicators — searchable with FTS5, and
pivotable by indicator: `index search --domain evil.example.org`,
`--ip 203.0.113.7`, `--url <exact URL>`, or `--hash <SHA-256 or
prefix>`, with no search terms needed, and `index search
--participant alice@example.com` finds every message involving that
address in any role. Tag reports as you review
them — `tags add <report> Relevant` — in the sidecar `exports/tags.db`
(never in the index, so a rebuild cannot wipe a tag); `tags list`
shows every tag with its count, and `index search --tag Relevant`
finds the tagged reports. Deleting the index loses nothing;
`index update` rebuilds it. The tags file is the investigator's own
data, not derived — deleting it deletes the tags.
`gmail-toolkit labels inventory` shows the live account's current
labels, for comparison with what the Takeout carried. To build the
inventory from the Takeout alone — no API call, no OAuth — run
`gmail-toolkit labels from-takeout`: it counts the Labels each report
carries (from the search index when one exists, otherwise by walking
the reports) and writes the same `derived/labels/labels.json` the
viewer and the index read. Its IDs are the label names and unread
counts are blank; run `index update` afterwards to load it into the
search index. The label inventory and the deal extracts live in the
derived root (`derived/`, the sibling of `exports/`); if yours still
sit under `exports/labels/` and `exports/deals/` from before 2.61.0,
`gmail-toolkit exports migrate` moves them — plan first, `--apply`
to execute, never overwriting a destination file. Reports imported before 2.26.0 carry labels split
naively on commas — `labels repair --dry-run` shows how many would
change, `labels repair` rewrites only the Labels block in each
affected report's frontmatter (verified by re-parsing, and a second
run changes nothing), then `index update` loads the corrected labels
and `labels from-takeout` rebuilds the inventory from them. The
repair prints progress to stderr every 1,000 reports so a long run
never looks frozen (`--quiet` suppresses it), and it unfolds labels
carrying a folded-header newline (e.g. `Category Updates`) instead of
dropping the labels after it. To move to one label per brand,
`labels cleanup --dry-run` prints the plan from the
brand-label-review CSVs (renames, deletes, creates, and the message
impact) without any API call; `labels cleanup` applies it. It deals
only with labels: the messages under a deleted label keep the mail
but lose the brand filing, and re-filing them is `messages relabel`'s job. `labels cleanup --renames-only` runs just the rename
leg (one PATCH per label, the messages keep the label under its new
name) — the least-damaging leg first, with no creates and no
deletes. `labels cleanup --plan-output <file.csv>` writes the full
plan to a CSV (one row per operation: old label, new label, message
count) so the changes can be reviewed before an apply; plan CSVs
live in `plans/` (git-ignored), so pass `--plan-output
plans/<name>.csv` on future runs. With `--renames-only` it lists
just the renames. A label Gmail refuses with HTTP 400 or 404 is
skipped with a note and the run continues, so one bad label cannot
abort the rest. Re-point the filters to
the brand labels before
running it, or new mail re-creates the per-sender label. Duplicate
labels — the same brand under two spellings, e.g. `Home Depot`
and `Homedepot` — are merged by `labels merge`: it detects the
pairs from the live list, moves each loser label's messages to the
survivor with `batchModify`, then deletes the loser. It defaults
to the plan (printed, and written to CSV with `--plan-output`);
only `--apply` executes it. The survivor is the canonical
spelling, pinned in the derivation so the pair cannot re-form on
the next relabel or archive run; a loser holding nothing is a
pure delete, and every other empty user label is deleted in the
same plan. Empty system labels are excluded and named in the plan
— system labels are never deleted. Counts come from a joined
details file (`--details`, defaulting to
`derived/labels/details/joined_label_details.json` when it
exists, falling back to the old `exports/` location) or a live
fetch; each delete re-checks the label is still empty before
deleting it. Whether the live labels still match the
folders is `labels verify`'s job: one `labels.list` call plus a scan
of the top-level brand folders under `exports/`, read-only, printing
the counts per class (exact, name drift, collisions, folders with no
label, labels with no folder) and every drift row; `--plan-output`
writes the full CSV. It binds on existence and names only, not
message counts. The drift it finds is fixed by `labels
rename-folders`: it recomputes the drift set from the live labels
and the disk on every run and renames each drifted folder to its
live label's spelling — plan-first, only `--apply` executes it,
`--plan-output` writes the plan CSV (directory, label,
normalized_key, reports, frontmatter_old_brand). A destination
that is already a different directory is skipped, never merged; a
case-only rename is not a collision; an illegal target name is
skipped, never sanitized. An apply re-checks each folder against
the live labels before renaming it. Folders are renamed only —
the reports inside keep the old Brand in frontmatter, which
`labels repair` does not re-derive — that follow-up is `labels
rederive-brands`, which rewrites only the Brand line in each
mismatched report (plan-first, `--plan-output` writes folder,
old_brand, new_brand, reports), and `index update` follows, since
the index stores brand from frontmatter. The sender-string labels
the relabel never touched — a quoted display name plus an
angle-bracketed address, e.g. `"Sweet, Becky" <BSweet@novec.com>` —
are cleaned up by `labels cleanup-senders`: each message under one
is re-derived to the brand its own sender derives (the address in
the label name is never trusted), moved onto that brand label with
`batchModify` (created only when no normalized match exists live, so
a derived `Trendsource` lands on the existing `TrendSource`), and
the oddball is deleted once empty. Plan-first (`--plan-output`
writes label, target_brand, target_label, target_is_new,
target_has_folder, messages, with a quota estimate); an apply
re-derives and acts only on oddballs still present with the same
derivation, and re-checks a moved label is empty before deleting it. Re-filing
the messages is `messages relabel`: it groups the deleted labels by
sender address, lists each sender's messages (`from:{address}`) and
applies the brand label with `batchModify` (1,000 per call), newest
senders first. `--dry-run` prints the plan (senders, estimated calls
and quota) without any API call; `--sender <address>` re-files one
sender for a first run. It also checks recent messages against the
local archive and writes the missing ones (`--no-archive-check`
turns that off), and `--remove-labels` strips names from every
message labelled (nothing is removed by default). Deal digests can
be scraped before unsubscribing: `messages extract-deals` scans
the archived reports for Slickdeals (both
`deals@d.slickdeals.net` and `deals@da.slickdeals.net` by default,
`--sender` for one address), parses each message's saved `.eml`
plain-text part for deal blocks — store, title, deal price, list
price, score, link — and writes one CSV and one JSON under
`derived/deals/` with a timestamped name. Every row carries the
source email's date and message id, and the same deal repeating
across digests is one row per occurrence. Two honest limits: the
links are Slickdeals tracking redirects, kept as-is, and the
prices are point-in-time — a digest from last week is a
price-history record, not a live deal. A message with no saved
`.eml`, no plain-text part, or an unreadable `.eml` is counted
and skipped, and a "View Deal" no deal match covers is counted
as unparsed, so a digest that changed shape shows up instead of
silently losing deals. Local only — no Gmail API calls. A failed repair prints the report path
and the reason (the original is restored, so the report is left
mangled, never corrupted). `--workers N` repairs in N worker
processes (default 1 = sequential; measured ~1.3× at 4 workers on
a 1.5-CPU box — the file writes are the floor, so more cores help
more than more workers past them); a pool that cannot start falls
back to sequential, and a second run is idempotent, so it completes
whatever the first run left. The viewer's Labels
page is full-width with a filter box; for a from-takeout inventory it
hides the ID column (it would repeat the Name) and the Unread column
(it would be blank on every row). The Deals page shows the Slickdeals
snapshots the same way — latest run by default, a picker for older
runs, search, a store filter, and sorting including a computed
savings column — with each date linking back to the source report.
To see why a message carries a
label, `gmail-toolkit filters list` exports the live filter list to
`exports/filters/filters.json` — each filter's criteria and actions,
shown on the viewer's Filters page with label IDs resolved to names
via the label inventory. Filters are account settings, not messages,
so they are not in a Takeout; reading them needs the
`gmail.settings.basic` scope, so delete `credentials/token.json` once
and sign in again the first time you run it. It never creates or
changes a filter. The live list works but returns only a subset of
the account's filters for some accounts (346 of 999 — see
KNOWN_ISSUES.md), so the complete list comes from the web UI's own
export: `gmail-toolkit filters import mailFilters.xml` reads Gmail's
export directly, or `filters import filters.md` reads the Filters
page saved as a Markdown table. `gmail-toolkit filters export
<file.md|file.json>` writes the same filters as Gmail's import XML
(`mailFilters.xml`), the format the web UI's "Import filters"
accepts — the only way to restore a filter set after a bulk delete,
since the API has no import/export. Import creates new filters and
auto-creates the labels they name. `filters consolidate` is the one
filters command that changes filters: it merges per-sender filters
into one filter per domain, plan-first (`--plan-output
plans/consolidate-plan.csv`, only `--apply` executes). A domain
consolidates only when its filters agree on one label value
(compared normalized) and agree on every action except never-spam,
which is unioned; the plan lists exactly which members gain the
label and/or never-spam, domains that disagree on the label are
skipped whole, and the apply deletes each domain's old filters
before creating its replacement (the account caps at 1,000
filters) and verifies it live. Plan from a fresh web-UI export
with `--from-xml mailFilters.xml` — the live list only ever
returns part of the account's filters, so the export is the
grouping source and the live list supplies the filter IDs;
unmatched members are reported in the `unmatched` CSV column and
never deleted, and `--apply` needs the same file. A domain that
already has a domain filter is cleaned up instead of skipped
(plan status `cleanup`, deletes only): stragglers the domain
filter covers are deleted, a straggler with a different label is
kept, the domain filter itself is never deleted. Created filters
apply to new mail only.

## 3. Define the structure

The structure comes from a brands file plus a plan file. Edit the
brands file first — it maps domains to brands, so it is where the
grouping is decided. A domain with no mapping is not left as
`Individual`: the brand is derived from its registrable domain
(`slickdeals.net` -> `Slickdeals`, `em.target.com` -> `Target`),
unless it is a generic/free-mail domain, which stays `Individual`.
To glean a brands file from the archive instead of writing one by
hand, run `gmail-toolkit brands suggest` — it counts messages per
sender domain in the index and writes the derived mappings to
`brands.json` for review. The same derivation applies at index
time, so `index build` derives it for every report and `index
update` derives it for new or changed reports and re-derives it
for rows stored as empty or `Individual` — after regenerating
`brands.json`, `index update --brands brands.json` applies the new
mapping without moving any files or rebuilding the whole index.
For a sending-infrastructure domain (Mailchimp, SendGrid, and the
rest), the brand comes from the sender's display name instead of
the domain, since the domain is the sending service, not the
sender; `brands suggest` never suggests those domains, because
their brand varies by sender.

```json
{"example.com": "ExampleBrand", "other.com": "OtherBrand"}
```

```bash
gmail-toolkit organize plan --exports-dir exports --output organize-plan.json
```

The plan is one entry per sender: email, brand, label path, report
count, sorted by email. Brands resolve from the *current* brands
file, not from the reports, so editing the brands file and re-running
`organize plan` reshapes the plan. `--min-count N` leaves out small
senders. Then open `organize-plan.json` and edit it by hand — rename
a branch, merge two brands, drop a sender. The edited file *is* the
structure that gets applied.

## 4. Apply it to the live inbox

```bash
gmail-toolkit organize apply organize-plan.json --dry-run
gmail-toolkit organize apply organize-plan.json --log organize-apply.jsonl
```

Apply creates any missing labels and moves each sender's inbox
messages under its planned label (`Archive-Brands/<Brand>/<email>`
by default), one batch per sender. Run the dry run first — there is
deliberately no confirmation prompt, so the dry run is the guard.
`--keep-inbox` tags messages without removing them from the inbox;
`--limit N` caps messages per sender; `--log` appends one JSON
record per entry plus a summary record, so the outcome survives the
terminal. A failing entry is recorded and skipped, never fatal to
the rest of the plan. Re-running apply is safe: already-moved
messages no longer match `in:inbox`, so they are found zero times.
Check the result with `gmail-toolkit labels inventory`.

For a large Takeout, `gmail-toolkit mbox import <file.mbox>
--parallel 4` imports it in four processes (measured 1.8x on 4 cores
for an HTML-heavy import); a failed run leaves the chunks for a retry
with `--resume`. Note the parallel mode needs a single loose .mbox
file, not a directory or a Takeout .zip, and it needs roughly one more
copy of the file free beside the source while it runs.

## What lives where

| Thing | Location |
|---|---|
| Reports + `.eml` files | `exports/<Brand>/<Sender>/` |
| Search index (derived cache) | `exports/index.db` |
| Tags (investigator workspace) | `exports/tags.db` |
| Import journal | wherever `--log` pointed (`import.jsonl`) |
| Apply journal | wherever `--log` pointed (`organize-apply.jsonl`) |
| Organize plan (the structure) | `organize-plan.json` (or your `--output`) |
| Brands mapping | your brands JSON file, or the built-in defaults |
| OAuth credentials / token | `credentials/credentials.json`, `credentials/token.json` (git-ignored) |

## Quota, retries, and logs

Live runs pace themselves against Gmail's quota: every call books
its published cost (list/get 5 units, label writes 5, `batchModify`
50, a batch call 5 per sub-request) against a token bucket refilled
at 2,400 units/min and capped at a 250-unit burst, so spend is
steady at ~40 units/sec instead of the whole budget going out at
once — a rolling 60-second cap alone let 2,375 units out in ~7s and
the server refused most of a 1,000-message fetch (live, 2026-11-13).
Google documents 6,000 units/min per user, but live full runs
tripped near 3,000/min, and the pacer only sees this process's calls
(your phone and the web UI share the same bucket), so the budget
sits below both. `GMAIL_QUOTA_UNITS_PER_MINUTE` overrides it. A
quota refusal retries after a full 60 seconds, not the usual
doubling backoff — the minute's allowance is spent, and a retry a
second later lands in the same spent minute. Batch fetches run 25
messages at a time and archive runs are sliced 100 at a time, so a
fatal error in a later slice leaves earlier slices already archived.
Other transient failures (429/5xx, socket timeout, dropped
connection, TLS/DNS error) retry with backoff; a non-retryable 4xx
raises at once. Each attempt waits up to 120 seconds
(`Settings.http_timeout_seconds`): the googleapiclient default is
60s, and a large account's filters list takes ~65s to answer, so 60s
fires before the response arrives and the failure looks like a
network timeout instead of the server's real answer.

Every run leaves a record. Without `--log-file`, each run writes
`logs/<command>/<timestamp>.log` (one file per run, never mixed;
`GMAIL_AUTO_LOG=0` turns it off) and prints where it went;
`--log-file <path>` before the subcommand writes there instead and
always gets the full DEBUG record. `--verbose` before the subcommand
adds debug logging to stderr. Every live API call is logged with its
method name and duration, and label-mutating commands log one line
per label touched, so the log is an audit trail of what changed.
Each log starts with a header naming the run (date, command,
version).

## Limits to know before you start

- **Sender-level, not message-level.** The join key between the
  Takeout and the live inbox is the sender. Your Takeout labels are
  recorded in the reports and the index, but they are not restored
  onto the same live messages — that would need one Message-ID
  search per message, which is prohibitively slow at scale.
- **The Takeout is a snapshot.** Apply queries the live inbox per
  sender, so messages that arrived after the Takeout get organized
  and messages deleted or archived since get skipped. Plan counts
  and live counts will not match exactly; that is what the dry run
  is for.
- **Label budget.** Gmail allows up to 5,000 labels, but Google
  recommends 500 or fewer including nested labels, because more
  than that slows the account down — and every nested label counts
  separately. A per-sender plan with thousands of senders fits the
  hard cap but passes the recommended number; use `--min-count` or
  a brand-level plan to stay inside it.
- **No backfill.** `--save-eml` and `--extract-attachments` cover
  newly imported or archived messages only. Re-importing skips
  existing messages as duplicates, so it will not add `.eml` files
  or attachments to them. The live archive dedupes the same way:
  `archive contact` and `archive recent` skip a message whose
  `Message-ID` is already archived (from a Takeout import or an
  earlier live run) instead of writing a second copy.
- **The viewer is read-only and local.** It cannot organize
  anything (no buttons, no sign-in, binds `127.0.0.1` only).
  Organizing happens only through the `organize` commands above.
