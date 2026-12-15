# Scripts

Small tools that use the toolkit as a library. They are not part of
the `gmail-toolkit` command (nothing in `src/` imports them); they
are kept here the way `diagnostics/` keeps its one-off scripts. Run
them from the project root, in the project venv.

## archive_missing.py — sender backup check-and-fetch

Checks one sender's live Gmail against the local archive and fetches
only what's missing, so a sender can be deleted from Gmail with the
backup already proven — instead of trusting a `--limit N` archive run
to have reached everything. (Gmail's list can return the same
Message-ID more than once, so a `--limit` run can spend its whole
limit on duplicates and never reach the older messages: seen live
2026-11-24, 37 listings for 20 unique 000webhost messages, where the
first `--limit 20` run only reached the newest 10.)

```powershell
python scripts\archive_missing.py [--from DOMAIN-OR-ADDRESS] [--exports-dir exports] [--limit N] [--yes]
```

With no `--from` it prompts: `From (domain or address): `. Type a
domain (`000webhost.com`) to search `from:000webhost.com`, or a full
address (`clients@000webhost.com`) to search that sender only.
`--yes` skips both confirmations; `--limit` caps the live messages
considered.

### The two-stage review

1. **List first (cheap).** The script lists the live matches (5 units
   a page) and prints the live count before fetching anything else.
   If the count is over 500 it warns that the header check costs ~5
   units per message and asks whether to continue.
2. **Compare, then confirm.** It fetches only the `Message-ID` and
   `From` headers per message, compares each one against the local
   archive with the same dedup the archive path uses, and prints:
   live messages (Gmail IDs), unique messages (by Message-ID),
   already archived, missing, and duplicates within live. If
   anything is missing it prints the estimated archive cost (~10
   units per missing message: full + raw fetch) and asks
   `Archive K missing message(s)? [y/N]` before fetching anything.
   Declining either prompt exits 0 with `Aborted — nothing archived.`

A message with no `Message-ID` header cannot be proven archived
from headers alone, so it counts as missing; the archive step's own
dedup is the backstop and skips it with the proper reason if it is
already present.

### What it fetches

Exactly the missing messages (first Gmail ID per missing
Message-ID), via `archive_message_ids` with `save_eml=True` and no
labelling — the same dedup, slicing, quota pacing, and retry as
`archive recent`. The script installs the quota limiter exactly as
the CLI does before any API call; a standalone script does not get
the CLI's limiter automatically, and without it the header check
would go out unpaced.

### Example run shape

```text
Live messages matching from:000webhost.com: 37
Fetching Message-ID headers for 37 message(s)...
Live messages (Gmail IDs): 37
Unique messages (by Message-ID): 20
Already archived: 10
Missing: 10
Duplicates within live: 17
Estimated archive cost: ~100 units (10 message(s) x ~10 units).
Archive 10 missing message(s)? [y/N] y
10 archived, 0 skipped.
```

## archive_missing_label.py — label backup check-and-fetch

The `archive_missing.py` idea for a whole label: resolves the label
name to a Gmail label ID, lists the label's messages, checks each
one against the local archive, and fetches only what's missing — so
a label's mail can be deleted from Gmail with the backup already
proven. A label spans many senders, so the "already archived"
check cannot use one sender directory the way `archive_missing.py`
does: it looks each live message's RFC Message-ID up in
`exports/index.db` instead.

```powershell
python scripts\archive_missing_label.py [--label NAME] [--exports-dir exports] [--limit N] [--yes] [--no-index-check]
```

With no `--label` it prompts: `Label: `. The name matches the way
Gmail compares label names — case-insensitive, separators ignored —
so `coupons`, `Coupons`, and `Coupons.com` all find the same label.
`--yes` skips both confirmations; `--limit` caps the live messages
considered.

### The two-stage review

1. **List first (cheap).** The script resolves the label, lists its
   messages (IDs only, 5 units a page, every page followed), and
   prints the live count before fetching anything else. If the count
   is over 500 it warns that the Message-ID check costs ~5 units per
   message and asks whether to continue.
2. **Compare, then confirm.** It fetches only the `Message-ID`
   header per message, compares each one against the index in a
   single scan (`SELECT message_id FROM messages`), and prints:
   live messages (Gmail IDs), unique messages (by Message-ID),
   already archived, missing, and duplicates within live. If
   anything is missing it prints the estimated archive cost (~10
   units per missing message: full + raw fetch) and asks
   `Archive K missing message(s)? [y/N]` before fetching anything.
   Declining either prompt exits 0 with `Aborted — nothing archived.`

A message with no `Message-ID` header cannot be proven archived
from headers alone, so it counts as missing; the archive step's own
dedup is the backstop and skips it with the proper reason if it is
already present. Two live messages sharing one Message-ID count as
one unique message: only the first copy is archived, the second is
a duplicate within live.

### The index, and its freshness

The already-archived count comes from `exports/index.db`, so run
`gmail-toolkit index update` first to make it exact: a message
archived since the last index update is on disk but not in the
index, so it shows as missing — the archive step still will not
duplicate it (its per-sender dedup skips it with the existing
path). If there is no index at all the script errors and tells you
to run the update, unless you pass `--no-index-check`: then every
live message counts as missing and the archive step's dedup is the
only protection against duplicates.

One design note: the index stores no Gmail-ID column — the Gmail ID
lives only in report frontmatter and is not indexed — so the check
keys on the RFC Message-ID, which the index does store
(`messages.message_id`). That is why the review fetches headers,
and why it keeps `archive_missing.py`'s unique/duplicates
accounting instead of a Gmail-ID-only count.

### What it fetches

Exactly the missing messages (first Gmail ID per missing
Message-ID), via `archive_message_ids` with `save_eml=True` and no
labelling — the same dedup, slicing, quota pacing, and retry as
`archive recent`. The script installs the quota limiter exactly as
the CLI does before any API call; a standalone script does not get
the CLI's limiter automatically, and without it the header check
would go out unpaced.

### Example run shape

```text
Label: Coupons (Label_1)
Live messages in label 'Coupons': 3
Fetching Message-ID headers for 3 message(s)...
Already-archived counts come from exports/index.db; run `gmail-toolkit index update` first to make them exact.
Live messages (Gmail IDs): 3
Unique messages (by Message-ID): 2
Already archived: 1
Missing: 1
Duplicates within live: 1
Estimated archive cost: ~10 units (1 message(s) x ~10 units).
Archive 1 missing message(s)? [y/N] y
1 archived, 0 skipped.
```

## extract_cashback.py — Coupons.com cashback rows to CSV

Extracts cashback rows from the saved `.eml` files of one sender
directory into a Sheets-importable CSV — one row per receipt item
and one row per payment. Local only: no Gmail API calls, no auth,
no quota. Built for the Coupons.com mail from
`no-reply@abmarketing01.com` (25 messages archived 2026-11-24);
the two shapes it knows are that sender's receipt confirmations
(`Great job, we got your receipt!`) and payment notifications
(`You got paid! See your cash back`).

```powershell
python scripts\extract_cashback.py [--dir DIR] [--output CSV]
```

With no `--dir` it prompts: `Directory holding the .eml files: `.
`--output` defaults to `cashback.csv` in the current directory.
Only `*.eml` in the given directory is read, in sorted order, and
the `.md` report beside each `.eml` is never parsed — the plain-text
part of the `.eml` is the source. A message without a saved `.eml`
is skipped and counted.

### Columns

`email_date, type, store, trip_date, product, amount, message_id,
report_path`. `type` is `receipt` or `payment`. `email_date` is the
`.eml` Date header as ISO `YYYY-MM-DD`; `trip_date` is the body date
(`MM/DD/YYYY`) converted to ISO. `amount` is the plain number without
`$` or commas (`1.0`, `2.0`) so Sheets sums the column. `report_path`
is the `.md` report beside the `.eml` (same filename stem), falling
back to the `.eml` path when the `.md` is absent.

### The blank-store quirk

The payment sentence reads `Your cash back in the amount of $2.0
for your shopping trip to on 03/08/2023 is in your PayPal account.`
— the store slot is empty. A payment records a blank store, never a
guessed one; if a store is present it is recorded as written. The
amounts match the receipt totals, but payments are never joined to
receipts — each message is recorded as what it says.

### What it counts

The run prints the `.eml` files read, the rows written (receipt
rows + payment rows), the messages skipped/unparsed with their
subjects, and the output path. A message matching neither shape
(the app notice `Our App Will Only Be Available For 1 More Month!`
is one) is skipped and its subject printed, never silently dropped.
A receipt with no items parses with zero rows; an `.eml` that cannot
be read, or one with no plain-text part, is skipped and counted.

## wellfound_digest.py — Wellfound job-digest check, archive, extract

Finds, checks, archives, and extracts the daily Wellfound job-alert
digests (from `team@hi.wellfound.com`), so a digest can be triaged
from a local JSON export instead of from the inbox. Built for the
Wellfound saved searches (Python Developer, Full-Stack, Data
Analyst, Analytics Engineer): the export is the input the triage
reads, and the archive is the proof the digest arrived.

```powershell
python scripts\wellfound_digest.py [--from ADDRESS] [--days N | --since YYYY-MM-DD]
    [--exports-dir exports] [--limit N] [--archive] [--extract]
    [--output JSON] [--csv] [--label] [--yes] [--dry-run]
```

Stages, each flag adding one:

1. **Find / check (default, no flags).** Lists the live matches and
   prints a date/subject table, then fetches only the `Message-ID`,
   `From`, `Subject`, and `Date` headers and classifies each message
   against the local archive: live, unique (by Message-ID), already
   archived, missing, duplicates within live. Same two-stage review
   and dedup as `archive_missing.py`.
2. **Archive (`--archive`).** Archives exactly the missing messages
   with `save_eml=True` — the `.eml` beside each report is what the
   extract stage reads — via the toolkit's own archive path. Asks
   first unless `--yes`; `--dry-run` prints what would be archived
   and stops. `--label` also files each message live under its
   derived brand label.
3. **Extract (`--extract`).** Local only, no Gmail API calls: reads
   the archived `.eml` files for the sender, harvests the Wellfound
   job links, sanitizes them, and writes one JSON record per job
   link to `<sender-dir>/wellfound-digest-jobs.json` (or `--output`),
   with a CSV copy beside it when `--csv` is given. A message with
   no job link is counted as unparsed and its subject printed —
   never silently dropped. `--extract` on its own re-extracts from
   the local archive without touching Gmail.

### Scheduling

The non-interactive form, for a daily run, is `--days 2 --yes
--archive --extract`: it archives anything new from the last two
days and refreshes the job export, prints a one-line summary, and
exits 0 when nothing is new. Run it from the project root, in the
project venv.

Linux cron (daily 08:00):

```cron
0 8 * * * cd /path/to/gmail-forensic-toolkit && .venv/bin/python scripts/wellfound_digest.py --days 2 --yes --archive --extract >> ~/wellfound-digest.log 2>&1
```

Windows Task Scheduler (daily 08:00, from an elevated prompt —
adjust the project and venv paths to the machine):

```powershell
schtasks /create /tn "Wellfound digest" /tr "cmd /c cd /d C:\path\to\gmail-forensic-toolkit && .venv\Scripts\python.exe scripts\wellfound_digest.py --days 2 --yes --archive --extract >> %USERPROFILE%\wellfound-digest.log 2>&1" /sc daily /st 08:00
```

### The export

One JSON record per unique job link (first source message wins),
deduplicated across digests:

`job_id, title, company, location, salary, url,
source_message_id, source_date, source_subject`.

`title` is the link text when the digest's link carries one
(generic "View job" / "Apply" labels are not titles). `company`,
`location`, and `salary` are null in version 1 — see below. The
`meta` block records the sender, the extraction time, the counts
(messages scanned / with jobs / unparsed / unreadable, jobs found),
and the format status.

### Sanitizing

Every exported URL is a canonical
`https://wellfound.com/jobs/<id>-<slug>`: click-redirect wrappers
are unwrapped only when their target is itself a Wellfound job
URL, tracking query params (`utm_*`, `mc_cid`, `fbclid`, `gclid`,
and the rest) and fragments are stripped, and the host is
normalized to `wellfound.com`. Anything that is not a Wellfound
job URL — a tracking pixel, an unsubscribe link, a link to
another host — is never exported.

### Digest format — unverified

No digest email had arrived when this extractor was written
(alerts were only turned on 2026-11-24), so the job-card layout
is unknown and version 1 does not guess at it: it harvests only
the job links, which are format-agnostic. The export's `meta`
block records `"format": "unverified"` until a real digest shows
where company, salary, and location sit relative to each link —
the raw `.eml` is preserved in the archive for exactly that
refinement, and the parser should be tightened on the first real
digest before anyone relies on the null fields being filled.
