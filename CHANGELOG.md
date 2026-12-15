# Changelog

## 2.71.5 — 2026-12-15

- **macOS CI trimmed to Python 3.13 (CI only, no behavior change).**
  The macOS 3.10–3.12 matrix legs were cancelled in queue on two
  consecutive runs without ever starting (runner starvation; macOS
  3.13 and the full Ubuntu/Windows matrix were green). They are now
  excluded from the matrix, leaving 9 jobs; README and
  `docs/workflows.md` updated to match.

## 2.71.4 — 2026-12-15

- **README screenshots (docs only, no behavior change).** The viewer
  now has a Screenshots section: reports workspace, deals, and label
  inventory in light and dark, captured headless at 1440×900 from the
  real viewer over synthetic fixture data (42 invented reports, no
  real mail). Shots live in `screenshots/` with a manifest recording
  page, theme, viewport, and capture method; a guard test keeps the
  files, manifest, and README references in agreement. Desktop only —
  the viewer is desktop-dense and has no mobile layout yet.

## 2.71.3 — 2026-12-15

- **README restructured (docs only, no behavior change).** The
  1,251-line README (250-line Description essay, exhaustive Usage
  command dump, deep-dives duplicating WORKFLOW.md) is now a
  ~320-line portfolio README: one-paragraph summary, feature list,
  quickstart with the five real scopes, a command-group map pointing
  at `--help`, condensed how-it-works, configuration, development
  gates, and troubleshooting. Operational detail that lived only in
  the README — quota pacing/retries, run logging, attachment
  filename sanitization — moved into WORKFLOW.md, which also drops
  two stale claims (only `organize` mutates Gmail; the old
  cleanup-senders design). Stale README claims corrected in passing:
  the scope table now lists `gmail.settings.basic` and names every
  Gmail-mutating command; the example report shows the current
  version.

## 2.71.2 — 2026-12-15

- **Windows CI test fixes (tests only, no behavior change).** First
  CI run after the 2.71.1 push failed 5 of 835 tests on
  windows-latest, all test bugs: three assertions embedded
  forward-slash OS paths against CLI output / `str(Path)` (now
  separator-normalized before asserting); the case-only
  rename-folders test used `exists()` to tell `GitHub` from
  `Github`, which NTFS cannot do (now asserts on directory entry
  names); the viewer new-tab-link guard read templates without an
  encoding, so cp1252 choked on a UTF-8 em-dash (now explicit
  `encoding="utf-8"`). Same-class sweep: every remaining
  encoding-less `read_text()`/`open()` in the test suite (19 more
  calls) now passes `encoding="utf-8"`, with `newline=""` on the
  CSV reads per the csv module contract.

## 2.71.1 — 2026-12-15

- **README/WORKFLOW truth pass (docs only, no behavior change).**
  README test count corrected (88 → 835, measured); both gate
  listings aligned with the real five-command gate (`scripts`
  scope and the `FORCE_COLOR=1` leg were missing in places);
  viewer route list completed (`/senders`, `/brands`, `/dates`,
  `/filters` were missing); theme-control wording updated to the
  Light/Dark/Auto icon picker in README and WORKFLOW; WORKFLOW
  version line, extract-deals output path (`derived/deals/`), and
  the `labels merge` details-file default corrected to match the
  code. Example report header now shows the current version.

## 2.71.0 — 2026-12-15

- **Viewer theme control now matches the Light/Dark/Auto spec.**
  The old "Theme: System" cycle chip is replaced by one bare
  colorized top-bar icon (amber sun = Light, blue moon = Dark,
  half-and-half = Auto) opening a dropdown with icon + label per
  option and a checkmark + highlight on the active mode. Auto is
  the default and follows the OS live; the stored value is the
  mode, and a legacy stored `"system"` maps to Auto so returning
  browsers keep their choice. Added the `color-scheme` meta tag,
  deduped the quadrupled palette token blocks to one definition
  per resolved theme (same neutral-gray + blue palette; `--border`
  strengthened), and added thin themed scrollbars with a stable
  gutter site-wide.
- **New-tab links carry `rel="noopener noreferrer"`.** The deals
  "View deal" link and the internal preview/raw new-tab links
  previously had `noopener` only; the guard test now covers every
  template.
- **Repo hygiene:** CI lints/formats `scripts/` too and runs a
  `FORCE_COLOR=1` pytest leg; `actions/checkout` and
  `actions/setup-python` bumped to v7 as a pair; grouped-monthly
  Dependabot for pip and github-actions; `docs/workflows.md`
  inventories the workflows/actions; per-repo `AGENTS.md` added.

## 2.70.0 — 2026-11-25

- **New script `scripts/wellfound_digest.py`: Wellfound job-digest
  check, archive, and extract.** Finds the daily job-alert digests
  from `team@hi.wellfound.com`, classifies them against the local
  archive (live / unique / already archived / missing / duplicates,
  same two-stage review and dedup as `archive_missing.py`), archives
  the missing ones with `save_eml=True`, and extracts the job links
  to `<sender-dir>/wellfound-digest-jobs.json` (CSV copy with
  `--csv`). Default is check-only; `--archive` fetches the missing
  messages (asks first unless `--yes`), `--extract` is local only
  and touches no Gmail API. The scheduled form is `--days 2 --yes
  --archive --extract` (cron and Task Scheduler examples in
  `scripts/README.md`). Exported URLs are sanitized to canonical
  `https://wellfound.com/jobs/<id>-<slug>` (click redirects unwrapped
  only to Wellfound job URLs, tracking params stripped, anything
  that is not a Wellfound job URL never exported); a message with no
  job link is counted as unparsed with its subject printed, never
  silently dropped. **Digest format is unverified:** no digest email
  had arrived when the extractor was written (alerts turned on
  2026-11-24), so version 1 harvests only the format-agnostic job
  links and leaves company, salary, and location null — the raw
  `.eml` is preserved in the archive so the parser can be tightened
  on the first real digest. Usage:
  `python scripts/wellfound_digest.py [--from ADDRESS] [--days N |
  --since YYYY-MM-DD] [--exports-dir exports] [--limit N]
  [--archive] [--extract] [--output JSON] [--csv] [--label] [--yes]
  [--dry-run]`. 31 offline tests in
  `tests/test_wellfound_digest.py`.

- **New script `scripts/archive_missing_label.py`: label backup
  check-and-fetch.** The `archive_missing.py` idea for a whole
  label: resolves the label name to a Gmail label ID (normalized
  match — case and separators ignored), lists the label's messages
  (IDs only, paginated), and checks each one against the local
  archive via `exports/index.db`, then archives exactly the missing
  messages with `save_eml=True`. Prints the two-stage review (live /
  unique / already archived / missing / duplicates within live),
  the estimated archive cost (~10 units per missing message), and
  asks before fetching. The already-archived count comes from the
  index, so run `gmail-toolkit index update` first to make it
  exact; `--no-index-check` skips the lookup entirely (every live
  message counts as missing, the archive step's dedup is the
  backstop). One design note: the index stores no Gmail-ID column,
  so the check keys on the RFC Message-ID (which the index does
  store) — that is why the review fetches headers and keeps the
  unique/duplicates accounting. Usage:
  `python scripts/archive_missing_label.py [--label NAME]
  [--exports-dir exports] [--limit N] [--yes] [--no-index-check]`.
  40 offline tests in `tests/test_archive_missing_label.py`.

## 2.69.0 — 2026-11-24

- **New script `scripts/extract_cashback.py`: Coupons.com cashback
  rows to CSV.** Reads the saved `.eml` files of one sender
  directory and writes one row per receipt item and one row per
  payment (`email_date, type, store, trip_date, product, amount,
  message_id, report_path`), for import into Sheets. Built for the
  Coupons.com mail from `no-reply@abmarketing01.com` (25 messages
  archived 2026-11-24): receipt confirmations (`Great job, we got
  your receipt!` — `You've successfully submitted your receipt for
  <store> on <MM/DD/YYYY> for the following:` plus `<product>
  $<amount> saved` per item) and payment notifications (`You got
  paid! See your cash back`). The payment sentence carries an empty
  store slot (`trip to on <date>`) — a payment records a blank
  store, never a guessed one, and payments are never joined to
  receipts. Amounts are plain numbers without `$` or commas so
  Sheets sums the column. A message matching neither shape (the app
  notice is one) is counted as skipped/unparsed with its subject
  printed, never silently dropped; an `.eml` that cannot be read,
  or one with no plain-text part, is skipped and counted the same
  way. Local only, no API calls. Usage:
  `python scripts/extract_cashback.py [--dir DIR] [--output CSV]`
  (`--dir` prompted for when omitted; `--output` defaults to
  `cashback.csv`). `scripts/README.md` documents the columns, the
  blank-store quirk, and the skip rule.

## 2.68.0 — 2026-11-24

- **New script `scripts/archive_missing.py`: sender backup check-and-fetch.**
  A `from:` search can return the same Message-ID more than once, so a
  `--limit N` archive run can spend its whole limit on duplicates and
  never reach the older messages (seen live 2026-11-24: 37 listings
  for 20 unique 000webhost messages, where the first `--limit 20` run
  only reached the newest 10). The script checks live against local
  before fetching anything: it lists the live matches and prints the
  live count, warns and asks before the header check when the count is
  over 500, then fetches only the `Message-ID` and `From` headers and
  prints the review (live messages, unique messages by Message-ID,
  already archived, missing, duplicates within live), and only after
  confirmation archives exactly the missing messages with `.eml`
  saved, through the toolkit's own archive path (same dedup, slicing,
  quota pacing, and retry as `archive recent`; no labelling). A
  message with no `Message-ID` header counts as missing — the archive
  step's own dedup is the backstop. The script installs the quota
  limiter exactly as the CLI does before any API call; a standalone
  script does not get the CLI's limiter automatically. Usage:
  `python scripts/archive_missing.py [--from DOMAIN-OR-ADDRESS]
  [--exports-dir exports] [--limit N] [--yes]`. `scripts/README.md`
  documents the two-stage review, the costs, and an example run.

## 2.67.0 — 2026-11-17

- **Viewer `/deals` page for the Slickdeals extracts.** The deal
  snapshots `messages extract-deals` writes under `derived/deals/`
  are now reviewable as a dense full-width table instead of raw
  CSV/JSON: a snapshot picker (latest run by default,
  `?snapshot=` for an older run), text search over store + title,
  a store dropdown with counts, sort on date, store, title, deal
  price, list price, computed savings, and score (prices sort
  numerically; a price that does not parse sorts last and its
  savings cell stays blank, never invented), and 100 rows per page
  with every control in the URL. Each date links to the source
  report (`/report/<path>`), each deal link opens in a new tab.
  The page reads the JSON only, follows the labels page's
  derived-first / old-`exports/deals/`-fallback contract (the
  fallback is flagged on the page), and a missing snapshot set is
  a normal empty state pointing at the extract command; a
  malformed snapshot is a warning banner with the picker still
  working. Read-only like the rest of the viewer; the nav gains a
  Deals link after Filters.

## 2.66.2 — 2026-11-17

- **Delete the unreferenced `config/brands.json` sample.** The
  five-entry file was an example copy of the built-in defaults that
  nothing read — the CLI uses `DEFAULT_BRANDS` in
  `src/gmail_toolkit/branding.py` when no `--brands` file is given,
  and the real mapping is the root `brands.json` that `brands
  suggest` writes. It had also drifted behind the defaults (missing
  the 2.59.0 canonical pins). The README's Configuration section and
  file tree no longer reference it.

## 2.66.1 — 2026-11-16

- **Plan `filters consolidate` from a complete filter export
  (`--from-xml`) and clean up stragglers on consolidated domains.**
  Two defects in 2.66.0, both found by the first live plan: the
  live `filters.list` only ever returns part of the account's
  filters (the plan saw 472 of 999), and that partial view defeated
  the label-conflict guard — two domains planned under one label
  while the near-complete web-UI export showed a second label at
  each, so applying would have dual-labelled their mail. And once
  a domain filter existed, the command skipped that domain on
  re-runs, so stragglers on consolidated domains could never be
  cleaned up. `filters consolidate --from-xml mailFilters.xml`
  plans from a fresh web-UI export instead: the export is the
  grouping source (the complete roster) and the stabilized live
  list is used only for filter IDs and verification. Each export
  member is matched to a live filter by from-address plus action
  signature (user label IDs, archive, never-spam, star, mark-read,
  mark-important, never-important, forwarding) — never by
  from-address alone, so a sender holding two filters with
  complementary actions pairs with the action-identical one. A
  member with no live match is reported as unmatched (listed in
  the new `unmatched` plan-CSV column) and nothing is deleted for
  it, while the domain still consolidates; live filters whose
  from-address is absent from the export are counted and left
  untouched. The plan prints both counts (export filters and
  live-seen, plus matched/unmatched). `--apply` requires the same
  `--from-xml` file and re-parses it, acting only on domains
  still present with the same membership and actions. The export
  path and SHA-256 are logged at plan and apply time. Second, a
  domain that already has a bare-domain filter is no longer
  skipped outright: its per-sender filters are examined one by
  one, and a straggler the domain filter's actions cover is
  deleted (plan status `cleanup`, deletes only, creates 0), while
  a straggler with a different label or extra criteria is kept
  with its reason, and the domain filter itself is never deleted.
  The 2.66.0 live-list mode is unchanged for fresh consolidations
  except for that cleanup, and the 2.66.0 plan CSV is superseded —
  re-plan from a fresh export.

## 2.66.0 — 2026-11-16

- **Merge per-sender filters into per-domain filters (`filters consolidate`).**
  The account carries one filter per sender (~999 live), and many
  senders share a domain and the same actions — nine
  `@trendsource.com` filters, eleven `@prismintelligence.com`
  filters. One filter whose criteria is the bare domain (`from:
  trendsource.com` — Gmail's `from:` matches any address at the
  domain) does the work of all of them. Grouping is by domain plus
  action agreement, never by domain alone: a domain is not a brand
  (`aol.com` splits two people, a survey platform's domain serves
  different clients), so a domain consolidates only when its
  filters agree on one label value (compared normalized, the same
  key `labels merge` uses) and agree on every action except
  never-spam, which is unioned — the plan lists exactly which
  members gain the label and/or never-spam. Star, mark-read,
  mark-important and forwarding differences block the domain, and
  anything the API cannot recreate (a delete, `SPAM` in
  `addLabelIds`, a category label) blocks it instead of creating a
  weaker filter. The plan is computed from the live account:
  `filters.list` is looped until the returned ID set is identical
  three calls in a row (one call returns a partial, growing
  superset live) plus `labels.list` to resolve label IDs to names.
  Plan-first like every other mutating command (`--plan-output
  plans/consolidate-plan.csv`, only `--apply` executes); the apply
  re-lists and recomputes, skipping any domain that changed since
  the plan, then per domain deletes the old filters before
  creating the replacement (the account caps at 1,000 filters)
  and verifies it live before moving on. Created filters apply to
  new mail only. Estimate from the Nov 11 export: 57 domains /
  166 filters -> 57 replacements (~999 -> ~890), 7 groups blocked
  on 5 domains; the live plan recomputes it. New API wrappers
  (`settings.filters.create/delete/get`, 5 units each) route
  through the existing quota pacer.

## 2.65.2 — 2026-11-16

- **Repo hygiene: plan CSVs live in `plans/` (git-ignored).** The
  five plan outputs (`verify`, `rename`, `merge`, `migrate`,
  `cleanup-senders`) sat loose in the project root as untracked
  files; the convention is now a `plans/` folder, ignored like
  `logs/`, with `--plan-output plans/<name>.csv` on future runs. No
  code change.

## 2.65.1 — 2026-11-16

- **Repo hygiene: `derived/` is now git-ignored.** The derived
  aggregates root (`derived/labels/`, `derived/deals/`) is built from
  real mailbox content, the same as `exports/`, but was missing from
  `.gitignore`, so its files showed up as untracked in the working
  copy. No code change.

## 2.65.0 — 2026-11-15

- **Sender-string label cleanup, reworked (`labels cleanup-senders`).**
  This supersedes the 2.64.0 design before it ever ran live: the
  parent-move and rename ops are dropped. Instead of restoring the
  15 deleted parent topic labels, each message under a sender-string
  label goes to the brand its own sender derives — the same
  `branding.resolve_brand` path the relabel uses, including the
  canonical pins — and the oddball label is then deleted. Parents
  become irrelevant; the rename op becomes unnecessary. For each
  oddball the plan lists its messages and fetches each sender with
  a batch metadata fetch (the address embedded in the label name is
  never trusted — a label can hold messages from other senders),
  deriving the brand per message. Each message moves onto its brand
  label with `batchModify` (1,000 per call); the brand label is
  created only when no normalized match exists live, so a derived
  `Trendsource` lands on the existing `TrendSource` instead of
  re-splitting a merged pair, and a brand that normalized-matches a
  system label is skipped, never filed under it. Detection is
  unchanged (the quoted-display rule, exactly the 40); the 64
  unquoted sender labels stay out of scope — taking them too is a
  designed extension point (a broader detection rule), not this
  command. Plan-first like `labels merge`: the plan prints one row
  per (oddball, target brand), so a split across brands is visible
  before anything moves, with a quota estimate (1 list, 5 per
  messages.list page, 5 per metadata fetch, 50 per batchModify, 5
  per create/delete, 1 per empty re-check) and `--plan-output
  <file.csv>` writing every row (label, target_brand, target_label,
  target_is_new, target_has_folder, messages); only `--apply`
  executes it. `--brands` takes a brands JSON file the way the
  relabel's does (built-in defaults when omitted or missing);
  `--exports-dir` is where `target_has_folder` is checked. The
  `--details` option is gone: counts are exact from the live
  listing, so no details file is involved. An apply re-lists the
  live labels, re-derives, and acts only on oddballs still present
  with the same derivation (the same (oddball, brand) groups over
  the same message sets), creates each brand label at most once per
  run, and re-checks a moved label is empty (one `labels.get`)
  before deleting it — a label that still holds messages after the
  move is NOT deleted. A per-label failure is skipped with a note
  and the run continues; the exit code is non-zero when anything
  was skipped or failed. Verified against the real label list:
  detection yields exactly the 40 oddballs, and the derivation
  prediction reproduces the expected shape — 31 distinct brands, 9
  labels to create, 189 messages, 3 to Individual, the 44-message
  Blizzard oddball onto the existing Blizzard label. Only 4 of the
  31 target brands have an export folder (Individual, Fullsail,
  Virginia, TrendSource) — the rest stay label-no-directory, which
  is the archive-coverage question, unchanged by this cleanup.
  `labels rederive-brands` is unchanged in this release.

## 2.64.0 — 2026-11-15

- **Sender-string label cleanup (`labels cleanup-senders`).** The live
  account still carries 40 labels whose name is a sender's full From
  header — a quoted display name followed by an angle-bracketed
  address, e.g. `"Sweet, Becky" <BSweet@novec.com>` or
  `Games/"Blizzard Entertainment, Inc" <noreply@em.blizzard.com>`.
  Detection is the quoted form: the loose "contains `<...@...>`" rule
  alone also matches 64 unquoted sender labels on the real account,
  which are a different population and are left alone. A nested
  oddball's messages move onto its parent label with `batchModify`
  (1,000 per call), then the oddball is deleted — but only when the
  parent exists as a live label; a missing parent is skipped, never
  created. A top-level oddball is renamed to its display name with
  `labels.patch` (`"Sweet, Becky" <BSweet@novec.com>` ->
  `Sweet, Becky`); a target that already exists as a different label
  (normalized) is skipped. Plan-first like `labels merge`: the plan
  prints (moves, renames, skips, and a quota estimate — 1 list, 5
  per messages.list page, 50 per batchModify, 5 per delete, 1 per
  empty re-check, 5 per patch) with `--plan-output <file.csv>`
  writing every row (op, label, target, messages); only `--apply`
  executes it. Counts come from the joined details file when present
  at its default path, else a live fetch, and an unknown count is
  never treated as zero. An apply re-lists the live labels and acts
  only on oddballs still present with the same target, re-checks a
  moved label is empty (one `labels.get`) before deleting it — a
  label that still holds messages after the move is NOT deleted —
  and re-checks a rename target is still free before patching. A
  per-label failure is skipped with a note and the run continues;
  the exit code is non-zero when anything was skipped or failed.
  Verified against the real label list: detection yields exactly the
  40 oddballs (5 top-level renames with the expected counts, 35
  nested). Note the nested 35 are all skipped at plan time on the
  current live list: their parents (`Billing`, `Games`, …) were
  deleted as empty labels by the merge, so the moves have no target
  until the parents are recreated — a follow-up decision, not
  something this command does on its own.
- **Frontmatter Brand re-derive (`labels rederive-brands`).** The
  2.63.0 folder rename left the reports inside the 55 renamed folders
  still carrying the old spelling in their frontmatter `Brand:` field,
  so the viewer shows both spellings as separate brands. This command
  fixes the files: for each report under `--exports-dir`, the
  frontmatter `Brand:` must equal its enclosing brand folder's name,
  and where it differs only that line is rewritten, preserving
  everything else byte-for-byte (it reuses the frontmatter
  parse/write helpers `labels repair` uses — no second parser). It is
  not `labels repair` (mangled Labels blocks only) and not the
  index-level `_rederive_brands` (index rows only) — this one fixes
  the files. Plan-first, grouped by folder (old brand -> folder
  name, report count per folder), with `--plan-output <file.csv>`
  writing every folder row (folder, old_brand, new_brand, reports);
  only `--apply` executes it. The plan lists every Brand/folder
  mismatch it finds, not just the 55 renamed folders, so review it
  before applying. `Individual/<sender>/` reports already carry
  Brand `Individual` and are no-ops; `.eml`/`.html`/`.json` siblings
  are never touched. A per-file failure is recorded and the run
  continues; the exit code is non-zero when anything failed. No Gmail
  calls — local only. Run `gmail-toolkit index update` afterwards:
  the index stores brand from frontmatter. Verified in scratch
  against the 55 verify-plan rows: the plan targets exactly those
  55 folders (110 reports with the old Brand), the apply rewrites
  all 110, and a re-plan comes back clean.
- **Typo fix (`labels verify`).** The summary printed "brand
  directorie(s)" (and "directorie(s) with no live label"); both now
  read "director(ies)", with a test asserting the corrected wording.

## 2.63.0 — 2026-11-14

- **Folder rename (`labels rename-folders`).** `labels verify` found
  the drift — 55 brand folders still carrying the pre-merge spelling
  (`Homedepot`) while the live label is now `Home Depot` — and new
  archives file under the canonical name, so those brands split
  across two folders going forward unless the old folder is
  renamed. `labels rename-folders` is that rename, plan-first like
  `labels merge`: it recomputes the drift set from the live labels
  (one `labels.list` call, 1 quota unit) and the disk on every run,
  never from a stale CSV, and prints the plan (folder -> live label,
  report count, and how many reports still carry the old brand in
  frontmatter) with `--plan-output <file.csv>` writing every row
  (directory, label, normalized_key, reports,
  frontmatter_old_brand); only `--apply` executes it. A folder
  whose destination is already a different directory is skipped
  with both folders left in place, never merged; a case-only rename
  (`GitHub` -> `Github`) is not a collision. A label carrying a
  character Windows forbids in a directory name is skipped as
  unrenamable — the target is never sanitized, the folder must
  equal the label. An apply re-lists the live labels and renames
  only folders still in the drift set with the same target spelling;
  a source that is gone, a destination that appeared, or a label
  that changed or vanished is skipped, a failed rename reports and
  the run continues, and the exit code is non-zero when anything
  was skipped or failed at apply time. Each rename is one atomic
  `os.rename`, so a re-run after a partial apply picks up the
  remainder. Folders are renamed only: the reports inside still
  carry the old spelling in their Brand frontmatter, and `labels
  repair` does not re-derive Brand — the plan column shows the size
  of that follow-up. Run `gmail-toolkit index update` afterwards:
  the index stores report paths. Verified against the real first
  verify run: the plan yields exactly its 55 pairs, no more, no
  fewer.

## 2.62.0 — 2026-11-14

- **Labels verify (`labels verify`).** Nothing checked that the live
  labels still matched the export brand folders — a label deleted
  live leaves an orphaned folder, a label created for a sender with
  no archived reports has no folder, and a folder can still carry
  the pre-merge spelling while the live label moved on. `labels
  verify` is the read-only check: one `labels.list` call (1 quota
  unit) plus a scan of the top-level directories under
  `--exports-dir`, matched on the same normalized key `labels merge`
  uses. It prints counts per class (exact, name drift, collisions,
  folder-no-label, label-no-folder) plus the exclusion counts
  (system, `CATEGORY_*`, nested `INBOX/By Sender/*` labels;
  reserved `labels/`/`deals/`/`filters/`/`calendar/` folders),
  every drift/collision/orphan-folder row, and the first 20
  orphan-label rows; `--plan-output <file.csv>` writes every row
  (class, directory, label, normalized_key). No `--apply` — there is
  nothing to apply. It deliberately does not compare per-folder
  report counts against label message counts: the details file is a
  point-in-time snapshot, so counts drift legitimately after any
  archive run.

## 2.61.0 — 2026-11-13

- **Derived root (`derived/`) + `exports migrate`.** Everything used to
  hang off one `--exports-dir`: the 328k message reports in ~1,900
  brand folders, plus the small derived artifacts a human wants to
  find. The aggregates now live in a sibling root instead —
  `derived/labels/` (inventory, details, snapshots) and
  `derived/deals/` (timestamped CSV/JSON) — while `exports/` keeps
  the message archive plus `index.db` and `tags.db`, which stay
  put. New writes go to `derived/` by default (`labels inventory`,
  `labels details`, `labels from-takeout`, `messages extract-deals`,
  and the `labels merge --details` default), each with a
  `--derived-dir` override. Every reader of the old paths checks
  the new location first and falls back to the old one with a log
  note (viewer Labels page, `filters export`, `labels merge`,
  `index update`), so nothing breaks before migrating. `exports
  migrate` moves the existing files (plan-first, `--plan-output`,
  only `--apply` executes): copy, verify by size, then delete the
  source; a destination file is never overwritten — a collision is
  skipped and both copies stay — and the old directories come down
  only when nothing is left in them. `filters/` and `calendar/`
  stay under `exports/` for now; they are later migrations if
  wanted.

## 2.60.0 — 2026-11-13

- **Deal extractor (`messages extract-deals`).** Slickdeals is the
  heaviest sender on the account, and its digests are the only
  reason the mail was kept — so before unsubscribing, the deals
  come out first. The command scans the archived reports under
  the exports dir for the sender (both Slickdeals addresses by
  default: `deals@d.slickdeals.net` and `deals@da.slickdeals.net`,
  `--sender` for one address), parses each message's saved `.eml`
  plain-text part for deal blocks (store, title, deal price, list
  price, score, link), and writes one CSV and one JSON under
  `exports/deals/` with a timestamped name
  (`slickdeals-deals-<YYYY-MM-DD-HHMMSS>.csv/.json`). Every row
  carries the source email's date and message id, and the same
  deal repeating across digests is one row per occurrence —
  duplicates are the history, not an error. Verified on the real
  2026-11-10 digest: 17 of 17 deals extracted, 0 unparsed. The
  last deal in a digest can carry no link (its "View Deal" is
  followed straight by the "See All" link) — that deal is kept
  with an empty link, not dropped — and a "View Deal" no deal
  match covers is counted as unparsed and logged, so a digest
  that changed shape shows up instead of silently losing deals.
  Two honest limits: the links are Slickdeals tracking redirects,
  kept as-is (resolving them would be one HTTP follow per link),
  and the prices are point-in-time — a digest from last week is a
  price-history record, not a live deal. Local only: no Gmail API
  calls, no quota. The parser is keyed by sender address, so
  another sender's digest format can be added later; Slickdeals
  is the only one for now, and `--sender` for an address with no
  parser fails loudly instead of parsing with the wrong one.

## 2.59.0 — 2026-11-13

- **Merge duplicate labels (`labels merge`).** The joined label
  details from 2026-11-13 showed 33 duplicate pairs live on the
  account — the same brand under two spellings (``Home Depot`` /
  ``Homedepot``, ``Pizza Hut`` / ``Pizzahut``) — leftovers the
  create-time uniqueness check never saw, because they predate it or
  came in through another path. `labels merge` detects the pairs
  from the live list (same normalized name: casefolded, separators
  stripped), moves each loser label's messages to the survivor with
  `batchModify` (1,000 per call), then deletes the loser; a loser
  holding nothing is a pure delete, not a merge, and every other
  empty user label is deleted in the same plan. Empty system labels
  (CHAT, TRASH, DRAFT, STARRED, YELLOW_STAR on this account) are
  excluded and named in the plan — system labels are never deleted.
  Counts come from a joined details file (`--details`, defaulting
  to `exports/labels/details/joined_label_details.json` when it
  exists) or a live fetch of every label's details; an unknown
  count is never treated as zero. Each delete re-checks the label
  is still empty (one `labels.get`) before deleting it, since mail
  may have arrived since the plan was built. The command defaults
  to the plan (printed, and written to CSV with `--plan-output`);
  only `--apply` executes it. A label Gmail refuses with HTTP 400
  or 404 is skipped with a note and the run continues, and every
  pair logs its own line as it runs. On the real account the plan
  is 31 merges (5,723 messages to move) plus 207 pure deletes (3
  duplicate-pair sides and 204 other empty user labels), at an
  estimated 3,173 quota units to apply.
- **Brand pinning, so a merge cannot re-form.** The derivation
  produced both spellings — a display name as written (``Home
  Depot``), a bare domain title-cased (``Homedepot``) — so merging
  alone would split the pair again on the next relabel or archive
  run. Two layers, both in `branding.py`: domain pins in
  `DEFAULT_BRANDS` (34 domains, e.g. `homedepot.com` ->
  ``Home Depot``), and a canonical table
  `CANONICAL_BRAND_NAMES` (35 entries: one per pair plus 2 aliases
  for `Adam&Eve`, whose display-name variants normalize
  differently from the pair key), keyed by the normalized name
  that `resolve_brand_from_map` consults after
  resolving — so the squashed form derives the survivor even as a
  display name from a sending-infrastructure domain, and even when
  a brands file still maps the domain to the squashed form (a file
  generated by `brands suggest` derives the squashed name). The
  merge takes its survivor from the same table. Three pairs
  (`Billing/$AT&T`, the two `/`-path pairs) have no domain pin —
  derivation never produces `/`, `~` or `$` — but their table
  entries are the merge's survivor record.
- **`list_message_ids` takes `label_ids`.** The merge lists a
  loser's messages by label ID, not by a `label:<name>` search
  query: names carry spaces, slashes, tildes and apostrophes the
  search parser splits on.

## 2.58.0 — 2026-11-13

- **Timestamped label snapshots.** `labels inventory`, `labels
  details`, and `labels from-takeout` all overwrote the same files
  every run, so there was no history to diff a label change against
  — and labels do change (831 renamed in one cleanup). Each run now
  also leaves a timestamped snapshot under
  `exports/labels/snapshots/<YYYY-MM-DD-HHMMSS>/` (the inventory
  file, or the whole details directory with its per-label files and
  joined file). The file at the fixed path (`exports/labels/labels.json`,
  `exports/labels/details/`) stays the latest, which is what the viewer
  and the filters commands read, so nothing that reads the inventory
  had to change. An explicit `--output` / `--output-dir` snapshots
  beside the file it wrote, the same way.
- **Label exports log their saved path.** The per-run log already
  covered these commands, but the saved path was only printed to
  the terminal, never written into the log file. The inventory,
  details, and from-takeout commands now log the output path and
  the snapshot path, so the log records where the files landed.

## 2.57.0 — 2026-11-13

- **Quota pacing is a token bucket, not a rolling window.** The
  `--limit 1000` live run (2026-11-13 00:01 EST) crashed in its
  initial fetch: the pacer only capped the rolling 60-second total,
  so 19 batch calls went out back-to-back and put 2,375 units out
  in ~7s — the server refused 634 of 1,000 sub-requests even though
  the rolling total stayed under budget, and the retries made
  partial progress (634 → 328 → ~3 left) before the 3-attempt cap
  killed the run at 99% fetched with zero archived. The burst, not
  the minute's total, is what trips it. `QuotaLimiter` is now a
  token bucket refilled at the budget rate (2,400/min) and capped
  at a 250-unit burst, so the spend is steady at ~40 units/sec and
  a batch chunk waits ~3s for its tokens instead of the whole
  budget going out in seconds. The budget stays at 2,400: the
  completed 46-minute relabel sustained it with trips only on
  bursts, so the burst was the defect; if a smoothed run still
  trips, the log will show steady-rate trips and a budget cut is
  the next step.
- **Archive runs are sliced (100 messages per slice).** The same
  crash lost the whole run because `archive_message_ids` fetched
  everything up front and wrote nothing until the fetch completed.
  Each slice is now fetched, written, and filed before the next is
  fetched, so a fatal fetch error in a later slice leaves the
  earlier slices already archived, and progress shows as slices
  land instead of the terminal staying silent through a long fetch.

## 2.56.0 — 2026-11-12

- **Per-run logs nest by command.** The auto log files all landed
  in one flat `logs/` directory (`<timestamp>-<command>.log`),
  which gets noisy fast once every command logs every run. They
  now nest by command path — `logs/archive/recent/<timestamp>.log`,
  `logs/messages/relabel/<timestamp>.log`,
  `logs/labels/cleanup/<timestamp>.log` — so each command's history
  sits in its own directory and the filename is just the timestamp.
  Explicit `--log-file` paths are untouched, and existing flat
  files stay where they are (no migration). The parent directories
  already existed because `_attach_log_file` creates them, so this
  is a one-line change to `_auto_log_path`.

## 2.55.0 — 2026-11-12

- **`archive recent --label` files skipped messages too.** The
  dedup skip short-circuited the whole loop body, so a message
  already in the archive kept whatever labels it arrived with —
  including INBOX — even when the run was asked to file it. That
  was the documented rule ("already-archived ones are the
  relabel's job"), but it does not hold for mail arriving after
  the relabel finished: nothing else files those messages or
  strips INBOX from them. A skip now only skips the file write;
  the labelling step (add brand, remove `--remove-labels`) runs
  for skipped messages the same as for newly archived ones, and
  the "N labelled." count includes them. The labelling block is
  now one shared helper instead of inline code in one branch.

## 2.54.0 — 2026-11-12

- **Archive dedup skip names the existing report, plus `--force`.**
  The live dedup is a pure Message-ID match against the sender
  directory, and the mbox importer already knows ids collide (it
  logs them with a body-hash comparison; the live path has none).
  A skip used to print only the subject, so a wrong skip was a
  mystery. It now prints the existing report — `Skipped (already
  archived): <subject> (see <path>)` — in the terminal and the
  per-run log, so the match can be checked before acting. And
  `archive recent --force` bypasses the dedup check entirely and
  writes the message anyway (the filename is suffixed on
  collision, so nothing is overwritten): the escape hatch for a
  sender reusing a Message-ID or two header-less messages sharing
  a fallback id.

## 2.53.0 — 2026-11-12

- **`archive recent --inbox-only`.** Without a `--query`,
  `archive recent` lists the newest messages overall — All
  Mail, not the inbox. `--inbox-only` scopes the search to the
  inbox (`in:inbox`); it composes with `--query`, so
  `--inbox-only --query "from:x@example.com"` searches
  `in:inbox from:x@example.com`. The combination `--inbox-only
  --label --remove-labels INBOX` is the inbox-cleaning flow:
  archive the newest inbox message, file it live under its
  brand, take it out of the inbox.

## 2.52.0 — 2026-11-12

- **`archive recent` shows where each file was saved, logs the
  outcome, and can file the message live.** The per-message line
  now prints the full saved path (`exports/<Brand>/<Sender>/
  <file>.md`, with `(+ .eml)` when `--save-eml` is on) instead
  of the bare filename, and the per-run log records the same —
  before this, the log held the API calls but not what any run
  actually wrote. New `--label` flag: each newly archived
  message is also filed live under its derived brand label
  (created when missing, via the normalized lookup, so a live
  "Vendetta Online" matches a derived "Vendetta-Online");
  `--remove-labels` strips labels in the same call and requires
  `--label`. Archiving stays a pure local write by default, and
  a labelling failure never loses the archive — the file is
  already written, so it warns and continues. Only newly
  archived messages are labelled; already-archived ones are
  the relabel's job.

## 2.51.3 — 2026-11-12

- **Label lookup normalizes separators, not just case.** The
  full relabel finished on 2.51.2 except one sender:
  `noreply@vendetta-online.com` was skipped on a create 409 for
  brand "Vendetta-Online". The brand label already exists live —
  as **"Vendetta Online"** (space) — and Gmail treats the two
  names as one label, but the lookup only casefolded, so it
  missed it and the re-list after the 409 missed it again. Label
  names are now compared casefolded with every non-alphanumeric
  character stripped (Unicode letters and digits kept, so "Café"
  stays distinct from "Cafe"), in the relabel's live-label map
  and in `get_or_create_label`, which had the same gap.

## 2.51.2 — 2026-11-12

- **A quota refusal now waits out the minute, and batch fetches
  run 25 at a time.** The 2.51.1 run proved both halves of the
  previous fix and still died at Slickdeals: the pacer engaged
  228 times (115s of waits) and the retry fired all 3 attempts —
  but the backoff was 1.09s + 2.35s, and the bucket stayed empty
  through it, so the batchModify failed after 3 attempts in 5s.
  A quota 403 now sleeps a full 60s before retrying (a fresh
  window under both fixed-window and rolling enforcement), in the
  retry helper and in the batch-fetch retry, instead of the
  doubling 1s/2s backoff. And `batch_request_size` drops 100 →
  25, so no single batch call is a 500-unit burst: Slickdeals'
  207-message archive slice arrives in small chunks the pacer
  can space, instead of draining the minute's allowance in
  seconds (23 of its first 100 sub-requests were refused at
  once). The 2,400/min budget is unchanged — the sustained rate
  was never the problem; the burst was.

## 2.51.1 — 2026-11-12

- **The 403 rate-limit detector read the wrong key, and the
  budget was too high — both fixed.** The 2.50.4 detector looked
  for the reason in `error.details`, but the Gmail body carries it
  in `error.errors` (the classic Google format), so a live quota
  403 was never recognised as retryable and the 06:10 full run
  died on a batchModify after one attempt — the 2.50.4 tests had
  been written against an invented body shape, never a real one.
  The detector now reads `error_details` (what the client library
  itself parses, whichever key is present) and falls back to the
  raw content under `detail` / `details` / `errors`. And the
  pacer budget drops 4,800 → **2,400 units/min**: the pacer never
  waited once on the 06:10 run (the process stayed under 4,800 in
  its own accounting) yet the quota still tripped — the peak
  rolling minute was ~3,060 units, the trip minute ~2,940
  including Slickdeals' 178-message archive burst — so the
  effective limit for this account is well below Google's
  documented 6,000, and 2,400 sits below the observed trip point.

## 2.51.0 — 2026-11-12

- **Client-side quota pacing.** Every Gmail API call now books
  its published cost (list/get 5, label writes 5, batchModify 50,
  a batch call 5 per sub-request) against a rolling 60-second
  budget of **4,800 units/min — 80% of Google's 6,000 per-user
  limit** — and waits instead of sending a call that would cross
  it, so the tool cannot trip the limit on its own. The pacer
  lives in the retry helper every call goes through, so it covers
  all live commands, and a single call bigger than the budget is
  sent anyway rather than waited on forever. It can only see this
  process's calls; the account's other clients share the same
  bucket, which is why the budget sits below the limit. The
  server refusal plus the 2.50.4 retry stay as the backstop.
  Override with `GMAIL_QUOTA_UNITS_PER_MINUTE`.

## 2.50.4 — 2026-11-12

- **A 403 that means "slow down" is retried.** Google returns quota
  exhaustion as HTTP 403 `rateLimitExceeded`, not 429 — and the
  retryer only retried 429/5xx, so the full relabel run died on the
  first quota trip. `execute_with_retry` and the batch per-request
  retry now treat a 403 carrying reason `rateLimitExceeded` or
  `userRateLimitExceeded` (read from the error body) as retryable;
  any other 403 — permissions, for example — still fails at once.
  Observed live: the run labelled 569 senders (82,792 messages)
  before the quota tripped — first in Slickdeals' archive check,
  whose 172-message recent slice is a 1,720-unit burst, then on
  the next sender's list call, which aborted the run.

## 2.50.3 — 2026-11-12

- **Case-insensitive brand lookup, and a 409 no longer aborts the
  relabel.** Gmail treats label names as case-insensitive for
  uniqueness, but the relabel looked the brand up by exact name —
  so a brand live as "USPS" with the plan naming it "Usps" was
  missed, and the create failed HTTP 409 "Label name exists or
  conflicts", aborting the whole full run at the first such
  sender. The live map is now keyed casefolded (the same rule
  `get_or_create_label` already used — which is why the cleanup
  never hit this), and a create that still 409s re-lists and
  reuses the label when it is there, or skips that sender with a
  note when it is not. A failed create never aborts the run now.

## 2.50.2 — 2026-11-12

- **More detail in the relabel log.** Three lines, all from reviewing
  the live Slickdeals run: the per-sender line now names the labels
  removed (`Labeled 28214 message(s) from '...' -> 'Slickdeals',
  removed INBOX`); the archive check logs its recent-slice size
  before fetching (`Archive check: N recent message(s) for '...',
  only when non-empty); and a batch fetch that aborts now logs the
  failing message id and the error (`Batch fetch failed for message
  '...'`). The Slickdeals archive check hit a per-request HTTP 403
  whose message id and reason were not in the log — with these
  lines, the next one can be diagnosed from the log alone.

## 2.50.1 — 2026-11-12

- **Batch per-request retry.** A per-request error with a retryable
  status (429 / 5xx) inside an otherwise successful batch is now
  retried — only the failed requests, rebuilt fresh, as a smaller
  batch — instead of aborting at the first error with no retry.
  Observed live 2026-11-12: the Slickdeals relabel's archive check
  hit HTTP 429 "Too many concurrent requests for user" inside a
  `batchGet`, and the run aborted. The batch size is unchanged
  (100): the evidence does not establish the threshold, and the
  retry's smaller batch is what the concurrent-request limit
  cares about.
- **Archive check failure no longer aborts the relabel run.** Any
  `HttpError` from the archive check is logged as a skip and the
  run continues to the next sender — the labelling for that sender
  already happened, and the module's own docstring already
  promised this; the code now matches it. The next run finds the
  same messages again (the relabel is idempotent, and the archive
  check re-lists them).

## 2.50.0 — 2026-11-12

- **Messages module: `messages relabel`.** Re-files the messages
  that lost their brand filing when the per-sender labels were
  deleted (213,763 on the real CSVs). It groups the deleted labels
  by sender address and, per sender, lists its messages
  (`from:{address}`) and applies the brand label with `batchModify`
  (1,000 per call) — the `from:` search does the grouping
  server-side, so no per-message fetch is needed to tell whose mail
  it is. Senders run newest first (by the local index, falling back
  to plan order). `--dry-run` prints the plan with no API calls;
  `--plan-output` writes one row per sender; `--sender` re-files a
  single address; `--limit` caps the senders. A sender claimed by
  two brands in the review CSVs is skipped, not guessed at
  (`itpro@st.comptia.org` on the real CSVs); sub-label rows with no
  sender address are reported, not listed separately. A single
  sender or chunk that fails with HTTP 400 or 404 is skipped with a
  note and the run continues; 5xx/network still abort.
- **Archive check (on by default).** Recent messages per sender are
  checked against the local archive and written when missing — a
  second `from:{address} after:{date}` list per sender, where the
  date is the newest message in the local index or `--archive-since`.
  Only the recent slice is checked: fetching every touched message
  to learn its Message-ID first would cost more than the labelling
  itself. `--no-archive-check` turns it off; `--save-eml` is on by
  default here, so the archive stays previewable.
- **Removing labels (`--remove-labels`).** `batchModify` adds and
  removes in the same call, so stripping labels costs no extra API
  calls. Nothing is removed by default — the run only adds the
  brand label. Pass comma-separated names to strip them (the plan
  says so plainly, including that removing INBOX takes a message
  out of the inbox); the brand label being added is never removed.
- **Corrected estimate.** The earlier figure for this run (~30,000
  units, ~5 minutes, ~214 modify calls) was wrong: per-sender
  batching means one modify call per sender however few messages it
  has, so the real plan on the review CSVs is 1,895 senders,
  ~185,800 messages, 6,014 calls, ~119,000 units, about 20 minutes
  at the per-user limit. The plan itself computes these numbers
  from the CSVs, so the dry run shows the true estimate before an
  apply.
- **Docs:** the KNOWN_ISSUES.md `labels.delete` failedPrecondition
  entry is removed — all six labels it named are gone (five deleted
  on retry, one already gone), and the 400s proved transient on
  retry (`Games/Epic Games` failed once, then deleted in 0.52s).

## 2.49.0 — 2026-11-11

- **One log file per run, under `logs/`.** `--log-file` appends
  to a single file, so after a few runs nobody could tell which
  lines belonged to which run — the 2026-11-11 delete-leg
  diagnosis had to reconstruct the runs by counting API calls
  (the file held the Nov 10 renames plus both delete-leg runs).
  Every run now writes its own file automatically,
  `logs/<timestamp>-<command>.log` (local time, seconds
  included), and the CLI prints where it went. `--log-file`
  still overrides to an explicit path, and `GMAIL_AUTO_LOG=0`
  turns the automatic files off. Every log file — automatic or
  explicit — starts with a header line (date, command, version),
  so even an appended `--log-file` stays attributable. `logs/`
  is gitignored.

## 2.48.0 — 2026-11-11

- **A refused label no longer aborts `labels cleanup`.** The
  live delete leg died on `labels.delete` returning HTTP 400
  failedPrecondition for one plain user label (`Games/Epic Games
  <noreply@github.com>`, 1 message) — no filter referenced it, it
  is not a system label, and it has no child labels, so Gmail's
  reason for refusing it is unknown. Whatever the cause, one label
  must not kill a 4,058-call run: a rename, create, or delete that
  fails with HTTP 400 or 404 is now logged as a skip (`Skipped
  delete: HTTP 400: '<name>'`) and the run continues; the skipped
  label stays, listed in the terminal summary for a later retry or
  a web-UI delete. Anything else — a 5xx, a network error, a 429
  that exhausted its retries — still aborts the run, because that
  is about the environment rather than the label. Tests cover a
  400 skip on each of the three operations and a 500 still
  aborting.

## 2.47.0 — 2026-11-10

- **Per-label lines in the log for `labels cleanup`.** The 2.45.0
  log recorded each API call's method and duration only, so a
  renames run left 831 near-identical lines and no record of
  which label each call touched — and the 35 skipped labels went
  to the terminal only, never to the log. The apply now logs one
  line per label: `Renamed '<old>' -> '<brand>' (0.42s)`,
  `Created label '<brand>' (0.31s)`, `Deleted label '<name>'
  (0.38s)`, a reused brand label noted as reused, and every skip
  as a warning with its reason (`Skipped rename: label not
  found: '<name>'`). The log file is now an audit trail of what
  actually changed, not just a list of calls.

## 2.46.1 — 2026-11-10

- **Fix: the live renames run crashed before renaming anything.**
  `list_labels` routed through the shared pagination helper, which
  passed `pageToken` — but `labels.list` takes no `pageToken` (the
  discovery doc lists only `userId`, and the response carries no
  `nextPageToken`), so the real client raised `TypeError` on the
  first live call to it. `list_labels` is now a single call, like
  `list_filters`. The test fake's labels list is now strict about
  kwargs, the way the real client is, so this class of bug fails
  in tests instead of live. No labels were changed by the crashed
  run — it failed while resolving names to IDs, before any rename.
- **Fix: `--log-file` flooded the terminal with urllib3 DEBUG
  lines.** Dropping the root logger to DEBUG opened the stderr
  handler to every library's debug records. The stderr handler's
  level is now set explicitly (WARNING unless `--verbose`), and
  the file handler hangs off the `gmail_toolkit` logger only, so
  the log file carries toolkit records and never library chatter.

## 2.46.0 — 2026-11-10

- **`labels cleanup --plan-output <file.csv>`.** The dry run
  printed only the plan totals; now the full plan can be written
  to a CSV for review before an apply — one row per operation
  (``operation``, ``brand``, ``old_label``, ``new_label``,
  ``messages``). It is written in a dry run and before a live
  apply, and it only lists the legs that will run, so with
  `--renames-only` it lists just the 831 renames (old per-sender
  label, new brand name, message count each).

## 2.45.0 — 2026-11-10

- **Live API call logging + `--log-file`.** Every live Gmail API
  call is now logged with its method name and duration
  (`settings.filters.list`, `labels.patch`, `messages.batchModify`,
  ...): success at DEBUG, the final failure at WARNING with the
  attempt count and elapsed time. The log carries the operation and
  the timing only — never request or response bodies. Pass
  `--log-file <path>` before the subcommand (for example
  `gmail-toolkit --log-file api.log labels cleanup --renames-only`)
  to write the record to a file as well as stderr; the file always
  gets the full DEBUG record, even without `--verbose`, so a live
  run leaves a reviewable record of what ran, how long each call
  took, and what failed.

## 2.44.0 — 2026-11-10

- **`labels cleanup --renames-only` — the rename leg on its own.**
  Runs just the renames (one PATCH per per-sender label, the
  messages keep the label under its new name), with no creates and
  no deletes — the least-damaging leg first. The dry run prints
  only the rename leg (831 renames, 41,103 messages preserved on
  the real CSVs); the live apply renames only and reports how many
  were renamed vs skipped. The full cleanup (renames + creates +
  deletes) is unchanged.

## 2.43.1 — 2026-11-10

- **`labels cleanup` is labels-only.** The `--move-messages`
  option from 2.43.0 is removed: a label module deals with labels.
  Moving messages between labels is a separate messages module
  (planned, not yet built). The dry run still reports the message
  impact — 213,763 messages under the deleted labels keep the mail
  but lose the brand filing — and names the messages module as the
  place that will re-file them. The `list_message_ids_by_label`
  helper added for the move is removed with it (the messages
  module will bring it back). No behaviour change to the label
  operations themselves (831 renames, 2,673 deletes, 554 creates,
  4,058 calls).
- **diag4 verdict confirmed (KNOWN_ISSUES.md):** the fixed diag4
  (2.42.1) ran live 2026-11-10 — HTTP 200 in 33.17s, 360 filters
  on the single page, no nextPageToken — verdict "the API does NOT
  paginate for this account". The API's count varies between runs
  (346, then 360) against the web UI's 999, so it returns a
  different partial subset each time, not a fixed first page.

## 2.43.0 — 2026-11-10

- **`labels cleanup` — the one-label-per-brand cleanup, with a
  dry run.** Reads the brand-label-review CSVs
  (`labels-to-remove.csv`, `labels-to-create.csv`) and computes the
  plan: renames (a brand with exactly one label to remove and no
  brand label yet is renamed to the brand name with one PATCH —
  831 of the 1,385 brands, preserving 41,103 messages), deletes
  (the remaining per-sender and sub-labels), and creates (brand
  labels for brands with more than one label to remove). Brands that
  already have a brand label (the 206 keep set) resolve to that
  existing label, so their deleted labels' messages move to it —
  118 such brands carry 47,996 messages, and without this the plan
  would have counted them as movable but the apply would have
  skipped them. `labels
  cleanup --dry-run` prints the plan and makes no API call.
  Without `--move-messages` the plan is 4,058 calls and the 213,763
  messages under the deleted labels keep the mail but lose the
  brand filing; with it, those messages are moved to their brand
  label first (+5,691 calls, 9,749 total). (The `--move-messages`
  option was removed in 2.43.1 — a label module deals with labels;
  moving messages is the messages module's job.) The move is
  per-label (one `messages.list` per label, 500/page; one
  `batchModify` per label, 1,000 each), so the counts are exact, not
  one chunk over the total. Apply order: create/rename the brand labels first,
  then move messages, then delete the old labels. A label named in
  the plan but absent live is skipped, not fatal. Re-point the
  filters to the brand labels first, or new mail re-creates the
  per-sender label. New `gmail_api` helpers: `delete_label`,
  `patch_label` (rename), `list_message_ids_by_label`.

## 2.42.1 — 2026-11-10

- **diag4 verdict fix.** `diag4_gmail_filters_pagination.py` gave a
  "does NOT paginate" verdict off a 503 error response (top-level
  keys `['error']`, 0 filters), which says nothing about pagination.
  It now retries a 503 up to 3 times, only judges pagination on a
  successful (HTTP 200) response, and reports "inconclusive" when
  the endpoint keeps erroring. It also prints the client timeout
  (120s per call) so the wait is visible. No toolkit code changed.

## 2.42.0 — 2026-11-10

- **`filters import` reads Gmail's XML export.** `filters import
  mailFilters.xml` parses the web UI's own Atom-feed export (the
  format `filters export` writes) into `exports/filters/filters.json`,
  so the viewer Filters page shows the complete filter list. This is
  the fix for the incomplete API list (see below): the live API
  returns only 346 of the account's 999 filters, but the XML export
  carries all 999. The parser is the inverse of the export mapping
  (criteria `from`/`to`/`subject`/`hasTheWord`/`doesNotHaveTheWord`/
  `hasAttachment`/`excludeChats`/`size`+`sizeOperator`+`sizeUnit`;
  actions `label`/`shouldStar`/`shouldTrash`/
  `shouldAlwaysMarkAsImportant`/`smartLabelToApply`/`shouldArchive`/
  `shouldMarkAsRead`/`shouldNeverSpam`/`shouldNeverMarkAsImportant`/
  `forwardTo`), handles a filter applying several labels, and skips
  entries with an unknown property or no criteria, with a reason.
  Verified against a real 999-filter export: 999 parsed, 0 skipped,
  and export -> import -> export round-trips losslessly. The Markdown
  import (`.md`) is unchanged; the source is detected by suffix.
- **`diagnostics/diag4_gmail_filters_pagination.py`** — the live
  pagination test. It calls the filters endpoint, prints the raw
  response's top-level keys (especially whether `nextPageToken` is
  present), and follows a token page by page if one ever appears,
  then gives a verdict: pagination or a partial set. Run it from the
  project venv on the live account to settle the question
  empirically instead of trusting the documentation.

## Resolved — 2026-11-10 (no code change)

- **Gmail filters 503 cleared — but the API list is incomplete.**
  `gmail-toolkit filters list` works again (no more 503): after the
  filter count was brought under 1,000 (from 1,390 down to 999 per
  the web UI), the `users.settings.filters.list` endpoint answered
  normally and wrote `exports/filters/filters.json` with 346
  filters. However, a fresh web UI export (`mailFilters.xml`) taken
  right after shows **999 filters** — and every one of the 346 the
  API returned is in that export, so the API is returning only a
  subset: **653 filters exist in Gmail but are not listed by the
  API**. The API does not paginate (`ListFiltersResponse` has no
  `nextPageToken` in Google's discovery document), so the toolkit
  is not missing pages; the API itself returns the partial set.
  The 503 was server-side for this account and persisted at 1,390
  filters; getting the count under Gmail's 1,000-filter limit is
  what cleared the 503. The web UI export remains the complete,
  authoritative filter list. The `filters import` workaround
  (2.37.0) reads a Markdown snapshot, not the XML export; an
  XML-import path is the open fix if the viewer should show all
  999.

## 2.41.0 — 2026-11-10

### Added

- `filters export <file.md|file.json>` writes the filters as Gmail's
  web-UI import XML (`mailFilters.xml`, Atom feed with Google Apps
  namespace properties) — the format Settings → Filters and Blocked
  Addresses → Import filters accepts. The Gmail API does not speak
  that format, so the XML is the only way to make a filter set
  restorable after a bulk delete: import creates new filters (new
  IDs, duplicates allowed) and auto-creates the labels they name.
  Criteria map `from`/`to`/`subject` directly, `query` becomes
  `hasTheWord`, `negatedQuery` becomes `doesNotHaveTheWord`, and
  `size` splits into `size` + `sizeOperator` + `sizeUnit`; actions
  map `INBOX`/`UNREAD`/`SPAM`/`IMPORTANT` in `removeLabelIds` to
  `shouldArchive`/`shouldMarkAsRead`/`shouldNeverSpam`/
  `shouldNeverMarkAsImportant`, `STARRED`/`TRASH`/`IMPORTANT` in
  `addLabelIds` to `shouldStar`/`shouldTrash`/
  `shouldAlwaysMarkAsImportant`, `CATEGORY_*` to
  `smartLabelToApply`, and any other `addLabelIds` entry to `label`.
  The XML uses label names, so a live filter's opaque label IDs are
  resolved via the labels inventory when it exists; an ID that
  cannot be resolved is skipped with a warning, never written as a
  wrongly-named label. Built with ElementTree, never string
  concatenation, so sender/label strings are escaped structurally.

## 2.40.0 — 2026-11-10

### Added

- The inspector on the reports page opens the HTML preview in its
  own modal dialog from the "Original HTML" button, the same modal
  the full report page has; the "open in a new tab" link stays
  alongside it.

### Fixed

- The home page was slow at 300k reports because it ran two
  full-table aggregations on every load — and the expression wrappers
  (`NULLIF`, `date(...)`, `CASE WHEN`) defeat the indexes, so each
  load scanned the whole messages table. The index build/update now
  caches the home page aggregates (report/sender/brand/day counts
  plus the oldest/newest day) in `meta` under `home_summary`, and
  the home page reads that single row: measured 0.001s on a 300k-row
  index, down from ~0.9s. An index built before the summary computes
  the counts live until its next update, which writes the summary.
  The same release adds narrow indexes on `messages(sender)`,
  `messages(brand)`, and `messages(date_utc)`; an `index update`
  creates them on an existing database without a rebuild (no schema
  version bump).

## 2.39.0 — 2026-11-10

### Added

- The HTML preview now resolves embedded images and shows where the
  rest would have been. The parser captures inline images (a MIME
  part with a Content-ID and an image/* type) into
  `ParsedMboxMessage.inline_images`, keyed by the bare Content-ID;
  the preview rewrites `cid:` references to `data:` URIs from those
  parts, so logos and inline photos display under the existing
  `img-src data:` policy. Anything that still cannot display — an
  external image (still blocked by the policy, so no tracking pixel
  fires) or a `cid:` with no matching part — is replaced by a
  greyed-out box sized from the image's own width/height (or a 200x120
  default), carrying its alt text, so the layout still reads.
  Inline images over 2 MB become placeholders instead of megabytes of
  base64. The report page opens the preview in a modal dialog (a
  larger, focused view) instead of an inline 600px iframe; the
  "open in a new tab" link stays.

## 2.38.0 — 2026-11-09

### Added

- `archive recent`: archive the newest message(s) overall, or the
  newest matching a Gmail search with `--query` (e.g. `--query
  "in:inbox"`). Default `--limit 1` is the single newest message.
  It reuses the live archive pipeline (`--save-eml` saves the raw
  `.eml` beside each report, so the HTML preview works), and each
  message lands in its own `exports/<Brand>/<Sender>/` directory.

### Fixed

- Live archive dedup. The live path wrote the Gmail API message id
  as frontmatter `MessageID`, while the Takeout importer writes the
  RFC `Message-ID` header there, so the two could never match and a
  live fetch of an already-imported message wrote a second report
  with a suffixed filename. The live path now writes the RFC
  `Message-ID` header as `MessageID` (the API id is preserved
  separately as frontmatter `GmailID`), and messages without a
  `Message-ID` header get the same deterministic `mbox-<sha256-12>`
  fallback id the mbox importer uses, via one shared helper. Both
  `archive contact` and `archive recent` (and `batch process`, which
  calls the former) now skip a message whose Message-ID is already
  in its destination sender directory or already seen in this run,
  reusing the mbox importer's dedup tracker, and report it as
  "already archived, skipped" instead of writing a second copy.
  Known limit, documented in the fallback test: the two parsers'
  plain bodies can differ by a trailing newline, so a header-less
  message dedupes within a path but may not across paths; virtually
  every real message carries a Message-ID header, and that path
  dedupes across both (verified by a test that imports a Takeout
  message and then live-archives the same Message-ID).

## 2.37.0 — 2026-11-09

### Added

- `filters import <file.md>`: build `exports/filters/filters.json`
  from the Gmail web UI's Filters page saved as a Markdown table, so
  the viewer Filters page works while the live
  `users.settings.filters.list` endpoint 503s for the account (see
  KNOWN_ISSUES.md). Each table row becomes one filter in the same
  JSON shape the live list writes: `from:(address)` criteria become
  `{"from": ...}`, `list:...` criteria become `{"query": "list:..."}`,
  and the actions map to `addLabelIds` (the label name, which is also
  the id the from-takeout labels inventory uses, so the viewer
  resolves it), `removeLabelIds` (`INBOX` for Skip Inbox, `SPAM` for
  Never send it to Spam), and `STARRED` for Star it. Markdown
  backslash escapes are undone, and a label that itself contains
  quotes (e.g. `Retail/"Bed Bath & Beyond" <...>`) survives. Rows
  that cannot be imported — an empty filter, an unknown criteria
  operator, an unknown action — are skipped with a line number and
  reason instead of failing the whole import, and the summary says
  how many were imported and from where. Imported filters get
  `id` values `imported-0001` ... so they are recognisable as a
  web-UI snapshot, not live API data; a later successful
  `filters list` overwrites the file with live data. Verified on a
  real 1,390-row export: 1,390 imported, 1 skipped (the empty
  filter), and the viewer shows "1390 filter(s)".

## 2.20.0 — 2026-11-07

### Added

- The viewer is now index-backed. When `exports/index.db` exists,
  `gmail-toolkit serve` reads the report list from it instead of
  re-reading and YAML-parsing every report file on each page load:
  home counts and `/reports` answer in milliseconds, and `/reports`
  is paginated at 100 per page (newest first, by message instant
  when the index has `date_utc`). Measured on 5,000 reports: `/`
  23.6s → 0.16s, `/reports` 20s and a 1.6 MB page → 0.07s and a
  35 KB page; at 300k reports the old scan extrapolates to ~27
  minutes per load. The search box is the same substring over
  sender, subject, brand, and type as before. Without an index the
  viewer falls back to scanning the files (correct but slow at
  scale, still paginated); a corrupt or otherwise unusable index
  also falls back. The viewer opens the index read-only and never
  creates or modifies it, and an index without `date_utc` (older
  schema) still works, ordering by the wall-clock date string.

## 2.19.0 — 2026-11-07

### Added

- `index search --label <name>`: only messages carrying that Gmail
  label. An exact label (so `Work` does not match `Homework`) and
  ASCII case-insensitive (so `inbox` matches `INBOX`). Like the
  indicator, tag, and participant filters, it works on its own with
  no search terms — every message carrying the label, most recent
  first — and combines with search terms and the other filters. The
  label comes from each report's `Labels` frontmatter, already
  stored in the index; no re-import or rebuild of the reports is
  needed (a plain `index build`/`index update` over the existing
  reports is enough).

## 2.18.1 — 2026-11-07

### Fixed

- Silence BeautifulSoup's `XMLParsedAsHTMLWarning` at the three
  places the toolkit parses mail HTML (sanitizer, tracking scanner,
  markdownify conversion). Some messages carry an XML document (an
  Atom feed, an automated XML payload) as their HTML part; the HTML
  parser handles it fine, but the warning fired three times per such
  message and flooded the console on a multi-gigabyte import. The
  suppression is scoped (`catch_warnings` around each call), not a
  global filter. No behaviour change: the content is parsed exactly
  as before.

## 2.18.0 — 2026-11-06

### Added

- Parallel import: `mbox import <file.mbox> --parallel N` splits one
  large .mbox into N chunks at message boundaries (`<stem>
  .parallel-chunks/partN.mbox` beside the source, with a manifest),
  imports them in N worker processes (the ordinary import path,
  unchanged, per chunk), then merges the reports into the exports
  dir and deletes the chunks and per-chunk exports. The import is
  CPU-bound, so threads do not help and processes do: measured 1.8x
  on 4 cores for an HTML-heavy import on this box (1m58s vs 3m33s
  single-threaded), with byte-identical output (10,000 files
  SHA-256-verified). The gain is less than the worker count — the
  split and merge are sequential and the workers share the disk.
  Chunks are reused on a resumed run when the manifest matches the
  source (re-split when it changed); each worker gets its own
  checkpoint (the chunk's resolved path, as the CLI passes for a
  loose file), so `--resume` picks up each chunk where it left off,
  and a failed run leaves the chunks for a retry. The combined counts
  are per-chunk sums plus a merged unique report count (cross-chunk
  duplicates are imported once per chunk they appear in, so
  `imported` can slightly exceed it). Per-chunk journals are
  concatenated into `--log` in chunk order, plus one combined
  summary. Refused: `--parallel` with `--limit` or `--dry-run`, fewer
  than 2 workers, and a directory or Takeout .zip source (it needs a
  single loose .mbox). When no worker pool can be created, the chunks
  import sequentially in-process instead. The standalone
  `split-mbox.py` script is superseded by this mode.

## 2.17.0 — 2026-11-06

### Added

- Participants table and a UTC instant column (index schema v6). A
  new `participants` table holds one row per (message, bare address,
  role) — from/to/cc parsed from the report's formatted sender and
  recipient strings, lowercased — so "every message involving X, in
  any role" is one indexed lookup instead of three LIKEs.
  `index search` gains `--participant` (exact bare address, any
  role, case-insensitive). Bcc is not in the report at all, so it is
  not in the table either. A new `date_utc` column holds the Unix
  epoch of the frontmatter wall-clock date in its timezone (zone
  name, numeric offset, or UTC; NULL when the date is unknown or the
  zone is ambiguous), and filter-only searches now order by that
  instant, most recent first, unknown dates last — so cross-timezone
  ordering is correct where wall-clock strings disagreed. A database
  from an older schema is fully rebuilt on the next update. Not
  covered: participant stats in `index stats`, a `--participant-role`
  filter, and tags in the viewer / tag stats / bulk tagging (still
  held).

## 2.16.0 — 2026-11-06

### Added

- Non-destructive tags on reports, in a sidecar database. `tags add`
  / `tags remove` / `tags show` / `tags list` work on `exports/tags.db`
  (schema v1: report path, tag, UTC timestamp), keyed by report path
  relative to `exports/`. Tags compare case-insensitively
  (`Relevant` and `relevant` are the same tag; the spelling stored is
  the one first added) and tagging is idempotent. The sidecar exists
  so the index can never wipe a tag: `index.db` is a derived cache
  that a rebuild deletes and recreates, and deleting it loses nothing
  the investigator added — tags survive a full rebuild, an
  incremental update, and deleting the index outright. `index search`
  gains `--tag`, which joins the sidecar with `ATTACH` (most recent
  first when used without search terms); with no tags database, a tag
  search matches nothing and creates no file. A report must exist
  under the exports directory to be tagged. Not covered: tags in the
  viewer, tag stats in `index stats`, bulk tagging (a shell loop over
  `tags add` does it for now).

## 2.15.0 — 2026-11-06

### Added

- Structured indicators for every imported message (stdlib-only).
  Each import extracts URLs (from plain-text bodies, `href`/`src`
  attributes in the HTML body, and the raw headers), their domains
  (lowercased hosts, port stripped), IP addresses (IPv4 literals and
  bracketed IPv6 from the Received chain, bodies, and HTML,
  validated with `ipaddress`), and a SHA-256 per attachment (over
  the decoded bytes the parser already holds). They land in the
  report frontmatter (`Urls`, `Domains`, `IPs`, `AttachmentSha256`)
  and in the journal's per-attachment records, and the index reads
  them into schema v5 (`urls`, `domains`, `ips`, `attachment_sha256`).
  `index search` gains `--domain`, `--ip`, `--url`, and `--hash`
  filters (exact value; a hash prefix also matches), usable on their
  own to pivot — all messages linking to a domain, carrying an IP,
  or holding an attachment hash, most recent first. `index stats`
  adds top domains, top IPs, and unique counts for both. A database
  from an older schema is fully rebuilt on the next update.
  `restore rebuild` preserves a report's indicator lists across a
  rebuild (it cannot recompute attachment hashes — the JSON payload
  holds no attachment bytes). Not covered: the live API archive path
  (no indicators there yet), URLs in a second or later HTML part
  (the parser keeps only the first, the same limitation as the
  report body), and unbracketed IPv6. Extraction is recall-oriented:
  a genuine-looking `1.2.3.4` that is really a version number is kept
  when it validates as an address; the index lets the investigator
  filter.

## 2.14.0 — 2026-11-06

### Added

- Checkpoint resume for `mbox import` (`--resume`). Every real
  import writes a checkpoint (`import-checkpoint-<hash>.json` in the
  exports dir, keyed by the resolved .mbox path) every 1,000
  messages and deletes it when the run reads the whole file. An
  interrupted run continued with `--resume` skips already-processed
  messages without re-fetching or re-parsing them: mailbox keys are
  sequential ints in file order, so the import seeks to the recorded
  key (the boundary scan still runs — every import pays it). The
  checkpoint is only trusted when the .mbox is unchanged (same
  source, size, and mtime); a missing, corrupt, or stale checkpoint
  starts from the beginning with a note. Journal records keep global
  message indices across the resume, and progress lines continue the
  global count. Measured on a 220 MB / 10,000-message file: the
  first 6,000 messages took 12.7 s and the resumed 4,000 took
  9.0 s (a full re-read would be ~21 s). Resume assumes the exports
  dir is untouched since the interrupted run: a report deleted
  meanwhile is past the checkpoint and is NOT re-created (re-run
  without `--resume` to rebuild it). Errored messages count as
  processed for resume purposes; `mbox verify` lists them as
  missing. `--resume` cannot be combined with `--dry-run` or
  `--limit`, and imports from a Takeout .zip cannot be resumed
  (their extracted file is temporary — extract the .mbox first).
  Dry runs never write checkpoints.

## 2.13.1 — 2026-11-06

### Fixed

- Date headers using a named timezone (UT, GMT, EST/EDT, CST/CDT,
  MST/MDT, PST/PDT) no longer warn `UnknownTimezoneWarning` and come
  back naive: a new shared `parse_date_header` helper
  (`gmail_toolkit/dates.py`) teaches `dateutil.parser.parse` the
  standard names via `tzinfos`, using the conventional offsets (the
  same table `email.utils` uses), so those dates are now aware and
  correct instead of being treated as UTC — a few hours wrong. All
  four Date-parsing sites use it (Takeout `parse_message`, the
  shallow preview summary, the API `process_email` path, and the
  `get_sender_timezone` inference, which now returns the zone name
  for such dates as documented). Truly unknown zone names still warn
  and come back naive, as before; a future dateutil version raising
  on the standard names is no longer a risk. Missing or unparseable
  dates still return None.

## 2.13.0 — 2026-11-06

### Changed

- `mbox preview` is now a shallow scan by default: it reads headers
  and the MIME structure only, skipping the body decode, HTML
  sanitising, attachment decoding, and per-message re-serialisation.
  Measured on realistic mail (HTML bodies + 20 KB attachments),
  preview runs about twice as fast (2.5 s vs 5.4 s in-process on a
  56 MB / 2,000-message file); the remaining cost is the stdlib
  parser building each message object, which no header-only trick
  avoids. Everything preview reports is unchanged except the two
  documented estimates: raw sizes are estimated from the `.mbox`
  file size (measured 0.18% high — the `From ` separators are not
  message bytes — and, with `--limit`, the estimate covers the whole
  file), and messages without a Message-ID are not checked against
  the exports (their fallback ids need body text) — they are
  reported as `unchecked` instead of new/duplicate. Attachment
  sizes are still exact (base64 is sized arithmetically, 4 chars =
  3 bytes minus padding). `preview --full` restores the exact scan:
  every message fully parsed, exact raw sizes, fallback ids for all.

## 2.12.0 — 2026-11-06

### Added

- Progress reporting for the mbox commands, so a large Takeout no
  longer looks frozen: the resolved source and size print first
  (`Scanning`/`Importing`/`Verifying ...`), zip extraction reports
  the entry and its size (and progress every 256 MB), and the scan
  reports every 1,000 messages. All progress goes to stderr, so the
  final summary on stdout stays clean; `import --quiet` suppresses
  the scan progress along with the per-message lines. New
  `progress` callback parameter on `import_mbox`/`preview_mbox`/
  `verify_mbox` (default off).

### Fixed

- Zip extraction read the whole `.mbox` entry into memory
  (`zf.read()`). It now streams in 1 MB chunks, so a multi-gigabyte
  Takeout no longer spikes RAM while extracting.

## 2.11.0 — 2026-11-06

### Added

- `mbox preview`, `mbox import`, and `mbox verify` now accept a
  directory or a Takeout `.zip` as well as a bare `.mbox` file
  (shared resolver in `cli/mbox.py`). A directory is scanned
  recursively for `.mbox` files and for `.zip` files holding `.mbox`
  entries; a `.zip` is read for its `.mbox` entries. A `.mbox`
  inside a zip is extracted to a temporary directory that lives for
  the command, and imported reports record the source as the path
  given, or `zip!entry` for an entry (never the temporary path; new
  `import_mbox(..., source_label=...)` parameter, defaulting to the
  file path as before). Exactly one match is used with no prompt;
  with several, you choose one at a numbered prompt when stdin is a
  terminal, and the command fails listing the matches otherwise, so
  a script never hangs on a prompt. No match, an unreadable zip, or
  a path that is none of .mbox/directory/.zip fails with a clean
  exit-1 error. An explicit `.mbox` path behaves exactly as before.

## 2.10.2 — 2026-11-06

### Fixed

- `test_save_eml_flags_in_help` failed when the environment forces
  colour on (e.g. `FORCE_COLOR=1`): Rich renders `--save-eml` as
  separate styled spans (`-`, `-save`, `-eml`), so the literal flag
  never appears in the raw `--help` output even though the flag is
  there and works. The test now strips ANSI codes before asserting,
  with a regression test that forces colour on and pins both sides
  (raw output lacks the literal flag, stripped output has it). No
  runtime code change.

## 2.10.1 — 2026-11-06

### Changed

- CI now runs on macOS as well as Ubuntu and Windows (matrix
  `ubuntu-latest, windows-latest, macos-latest` × Python 3.10–3.13),
  so the macOS leg is verified by CI on the first run after push.
  No code change.

## 2.10.0 — 2026-11-06

### Added

- Raw `.eml` archive (Takeout + live), opt-in and off by default:
  `mbox import --save-eml`, `archive contact --save-eml`, and
  `batch process --save-eml`. Each newly imported or archived
  message's raw bytes are written beside its report as `<stem>.eml`
  (atomic write, before the report that references it), with the
  filename and SHA-256 in frontmatter (`RawFile`, `RawSha256`), in
  the import journal, and in the index (schema version 4, with
  `eml_path`, `eml_sha256`, `eml_bytes`; older databases auto
  full-rebuild on update, as before). Takeout bytes come from the
  streamed mailbox message; live bytes come from one extra batched
  `format=raw` fetch in the same order (new public
  `gmail_api.decode_raw_message`, which restores the padding Gmail
  omits). `mbox preview` reports total raw files and bytes, so the
  job can be sized first; `mbox verify` checks every saved `.eml`
  exists and its hash matches frontmatter, reporting problems
  separately from missing reports; `restore rebuild` preserves a
  report's `RawFile` link when the `.eml` is still beside it
  (new shared `process_email.read_report_frontmatter`). A failed
  import message leaves no orphaned `.eml` behind, and the journal
  never claims a removed file was saved.

### Deliberately not done

- Backfill for messages already in `exports/` (re-imports skip
  them as duplicates; re-archives would write duplicate reports).
  A backfill pass that re-streams the `.mbox` and writes missing
  `.eml` files is a separate step.
- The viewer does not serve `.eml` files yet; they are files on
  disk beside their reports.
- The Takeout `.eml` is the message re-serialized from the parsed
  mailbox object, not a byte-exact slice of the `.mbox` (no `From `
  separator line); the recorded hash is of the bytes written.

## 2.9.0 — 2026-11-02

### Added

- `gmail-toolkit organize plan`: builds a JSON plan from the analysed
  reports (one entry per sender: email, brand, label path, report
  count, sorted by email). Senders group by bare address parsed from
  frontmatter Sender (display-name variants collapse; reports with no
  `@` address, including "Unknown Sender", are counted as skipped),
  brands resolve from the current brands file rather than frontmatter,
  `.attachments` directories are never scanned, and `--min-count N`
  leaves out small senders.
- `gmail-toolkit organize apply <plan.json>`: applies a whole plan to
  the live inbox — lists labels once (a new label cache, instead of
  one list call per sender as `organize labels` does), creates missing
  labels, and moves each sender's inbox messages with one batchModify
  per sender. `--dry-run` previews the whole plan, `--keep-inbox`
  tags without removing `INBOX`, `--limit` caps messages per sender,
  `--log` appends one JSON record per entry plus a summary record,
  and a failing entry is recorded and skipped rather than aborting
  the plan. Re-running is safe: already-moved messages no longer
  match `in:inbox`. The plan file is human-editable, so the reviewed
  structure — renamed branches, merged brands, dropped senders — is
  what gets applied, including entries whose `label_path` was deleted
  (re-derived from `brand`).
- `gmail_api.create_label` is now public (the `labels().create` call
  with retry); `get_or_create_label` uses it, so the create path is
  defined once.

### Deliberately not done

- Restoring Takeout labels message-by-message (the same message gets
  the same labels it had) is not part of this release: it needs one
  Message-ID search per message, which is prohibitively slow on a
  large mailbox. Sender-level organisation is the practical path.
- No interactive confirmation prompt on apply, by the same rule as
  `organize labels`: the dry run is the guard, so non-interactive
  use keeps working.

## 2.8.0 — 2026-11-01

### Added

- `gmail-toolkit mbox import --extract-attachments`: extracts each
  newly imported message's attachment bytes beside its report in a
  `<stem>.attachments` directory, via atomic writes, with relative
  paths recorded in frontmatter (`AttachmentPaths`) and in the
  index (schema version 3, auto-rebuilt from older schemas on
  update). Off by default; the summary reports files extracted and
  total bytes, and the journal records per-attachment paths and
  whether each was extracted. Filenames are treated as untrusted
  (basename only, illegal characters stripped, Windows-reserved
  stems prefixed, same-name collisions suffixed), and a failed
  message leaves no orphaned files behind.
- `mbox preview` now reports total attachment files and bytes, so
  an extraction job can be sized before running it.
- The index and the viewer skip `*.attachments` directories when
  collecting reports, so an extracted `.md` attachment is never
  indexed or listed as a report.

### Deliberately not done

- Extraction applies to newly imported messages only; re-importing
  does not backfill attachments for messages already imported
  without the flag (delete the report and re-import for one of
  those).
- The API archive path still does not fetch attachment bytes (that
  needs a per-attachment API call) and does not record attachment
  metadata yet; only Takeout imports do.
- `mbox verify` checks reports, not extracted files; the journal
  records their paths for auditing.

## 2.7.0 — 2026-11-01

### Added

- `gmail-toolkit mbox verify <file.mbox>`: a read-only back-check
  that re-streams a Takeout file and reconciles it against the
  exports, reporting verified, in-file duplicates, missing (with
  Message-ID, sender, and subject for each), collisions (same id,
  different body, including fallback-id collisions between distinct
  no-ID messages), and unparseable messages. Re-running an import is
  already safe (dedupe + atomic writes), so resume is just
  re-running it; verify is what proves it finished. Use the same
  `--brands` for verify as for the import.
- `gmail-toolkit mbox import --log <file.jsonl>`: appends one JSON
  record per message outcome (imported, duplicate, or error with the
  error text, plus report path and a full-body hash) and a summary
  record, so errors and skips survive the terminal.
- Full-fidelity frontmatter, for both API and Takeout reports:
  recipients (To, Cc), Gmail labels (names for Takeout, IDs for
  API), threading headers (In-Reply-To, References, Reply-To), and
  Authentication-Results. Takeout reports additionally carry the
  source file and attachment names with type and size.
- Index schema version 2: per-message columns for recipients,
  labels, attachment count and names, source file, and threading and
  authentication headers. A version 1 database is detected as a
  schema mismatch and fully rebuilt on the next `index update`.
  Old-format reports without the new keys index with empty defaults.
- `mbox preview` now also reports the label distribution of the
  file.

### Deliberately not done

- Attachment bytes are still never extracted; only metadata is
  recorded. Extraction to disk, referenced from the database, is a
  separate decision (attachments can carry malware).
- Search does not filter by label yet; labels are stored
  per-message but not yet a search filter or FTS term.
- The API archive path does not record attachment metadata yet;
  only Takeout imports do.

## 2.6.0 — 2026-11-01

### Added

- `gmail-toolkit mbox preview <file.mbox>`: a read-only scan of a
  Takeout file that writes nothing (not even the exports directory).
  Reports message count, date span in UTC, top senders, how many
  messages lack a Message-ID or a parseable date, the error rate, and
  how many messages would be new versus duplicates against the
  existing exports. Parse-only, so faster per message than an import;
  `--limit N` previews just the first N messages.
- `gmail-toolkit mbox import --dry-run`: runs the full import logic
  with writes disabled, reporting what would be imported, skipped as
  duplicates, or skipped as errors. `--quiet` on a real import prints
  only the summary instead of one line per message.
- Dedupe is now one shared implementation for import and preview, and
  the sender-directory path computation is split from the mkdir so
  dry-run and preview never create directories as a side effect.

## 2.5.0 — 2026-11-01

### Added

- SQLite search index over `exports/`, CLI only: `gmail-toolkit index
  build` (full scan into `exports/index.db`, `--db` to override),
  `index search <terms>` (FTS5 over brand, sender, subject, and body,
  best matches first with snippets, `--brand`/`--sender`/`--limit`
  filters), `index stats` (totals, breakdowns by brand/type/scope,
  top senders, tracking totals, date span), and `index update`
  (incremental refresh; a full build when no database exists yet).
  Labels (`labels.json`) and calendar events are indexed alongside
  messages. No new dependencies: `sqlite3` and FTS5 are standard
  library.
- Index design, as decided: the database is a derived cache, never a
  store. Each message row records its report's mtime and size, and an
  update re-scans the directory listing and re-parses only files that
  are new, changed, or gone; deleting the database is always a valid
  recovery. Nothing writes to it at archive/import time, so there is
  exactly one writer and one reader direction. Search terms are
  sanitised to word characters only (including dropping the bare-word
  FTS operators AND/OR/NOT/NEAR), so query input cannot reinterpret
  the FTS query.

### Deliberately not done

- The viewer is NOT wired to the index yet (phase 2, if phase 1 earns
  it). The file-based viewer is untouched.
- No per-message label membership in the index: report frontmatter
  does not carry it, so labels are inventory only.
- No auto-update on archive/import: run `index update` after adding
  reports. A manifest trade-off is documented in the module: a report
  edited in place with identical size and mtime would be missed until
  a full rebuild.

## 2.4.0 — 2026-11-01

### Added

- `gmail-toolkit mbox import <file.mbox>`: import a Google Takeout
  archive as forensic Markdown reports, offline, with no Gmail API call
  or OAuth. The parser is adapted from the companion mbox-explorer
  project (same decoding rules: RFC 2047 headers, charset fallbacks,
  sanitized HTML), but the output flows through the existing forensic
  pipeline — classification, tracking scan, branding, Markdown reports
  — into the same `exports/<Brand>/<Sender>/` layout, so the read-only
  viewer browses imports and API archives alike. Streaming via the
  standard-library `mailbox` module; no new dependencies.
- Import contract: duplicates skipped by Message-ID header (including
  messages already imported by an earlier run); messages without a
  Message-ID get a deterministic `mbox-<hash>` id so re-runs dedupe
  them too; a malformed message is counted and skipped, never fatal.
- The API archive path and the mbox importer now share one
  `get_sender_directory()` helper in `paths.py`, so both layouts stay
  identical by construction.

### Deliberately not done

- Attachment bytes are never extracted on import; only filename, type,
  and size are recorded in the report.
- No `SourceFiles/` cache for mbox imports: the `.mbox` file itself is
  the source of truth, so re-importing is the rebuild path and
  `restore rebuild` does not apply to them.
- The mbox-explorer project itself was NOT folded in or touched: its
  SQLite + FTS5 explorer stays standalone, as decided. Only its parser
  was adapted.

## 2.3.0 — 2026-11-01

### Added

- Read-only local viewer: `gmail-toolkit serve` starts a Flask app at
  `http://127.0.0.1:5000` (`--exports-dir`, `--port`) with home counts,
  a searchable + brand-filtered report list, rendered reports with a
  raw-Markdown view, the label inventory, and calendars + exported
  events. Templates ship in the wheel (`package-data` + `MANIFEST.in`,
  verified by inspecting a built wheel).
- New dependencies, both with major-version upper bounds: Flask and
  Markdown (for rendering report bodies). `types-Markdown` joins the dev
  stubs so `mypy src` stays clean.

### Security design (deliberate)

- Every viewer route is GET-only; there is no POST handler to secure.
- `viewer.py` never imports the auth or API modules, so it cannot call
  Gmail or see the OAuth token. Verified: importing the viewer leaves
  `gmail_toolkit.auth` unimported.
- Report paths are resolved and checked to stay inside the exports
  directory (`..`, absolute paths, and escaping symlinks get a 404).
- The server binds to 127.0.0.1 only and there is no `--host` flag, so
  the viewer cannot be exposed beyond the machine by accident. It uses
  Flask's built-in server: fine for a localhost viewer, not a
  deployment target.

### Deliberately not done

- No run/organize buttons in the viewer: driving Gmail from the browser
  would need a web OAuth flow and a mutation-capable localhost server,
  which is a larger security surface than this release takes on. The
  viewer reads exports; the CLI still does the work.
- No JavaScript or external assets in the templates: server-rendered
  pages only, so the viewer works with no network access.

## 2.2.2 — 2026-11-01

README rendering fixes, spotted on the live repo page. No code change.

### Fixed

- The Mermaid architecture diagram failed to render on GitHub
  ("Parse error ... got 'PS'"). Its node labels were unquoted while
  containing parentheses, and used `\n` line breaks outside quotes —
  both invalid in Mermaid's flowchart grammar. Every label is now quoted
  and breaks use `<br/>`, the documented GitHub-safe form.
- The License badge rendered as literal markdown text instead of an
  image. Its shields URL contained a space
  (`License: MIT-yellow.svg`), and markdown link destinations cannot
  contain spaces. The URL is now the hyphenated form
  (`License-MIT-yellow.svg`).

## 2.2.1 — 2026-10-31

Windows CI fix: the new Windows leg caught a POSIX assumption on its
first run (see below). No behaviour change on POSIX; no command, flag,
or export change anywhere.

### Fixed

- `test_save_token_writes_restricted_file` failed on Windows with mode
  `0o666` (438) instead of `0o600` (384). Cause: on Windows,
  `os.chmod` only toggles the read-only flag and cannot restrict access,
  so `_save_token`'s unconditional `chmod(0o600)` succeeded while
  leaving the file at its default permissions — silently pretending the
  token was owner-only. `_save_token` now chmods on POSIX only, with a
  comment saying why, and the test asserts `0o600` on POSIX only. On
  Windows the token file inherits the parent folder's ACLs, which on a
  normal single-user profile is user-private in practice; a real
  Windows ACL lockdown (pywin32/ctypes) is a separate piece of work,
  deliberately not shipped blind here, since it cannot be verified on
  this box and a wrong DACL could lock the user out of their own token.

## 2.2.0 — 2026-10-31

P1 and remaining staff-review items. No command names, flags, or export
locations changed; one deliberate behaviour change is marked below.

### Added

- Gmail batch fetching: scrape, digest, and archive now fetch messages
  with one batch request per 100 messages instead of one HTTP call per
  message, and label-detail fetching is batched the same way. Services
  without batch support fall back to sequential calls.
- `gmail_toolkit.settings.Settings`: one dataclass for page sizes, batch
  chunk sizes, and retry budgets, accepted by the API wrappers. The CLI
  uses the defaults; embedding callers can pass their own.
- `gmail_toolkit.services` Protocols for the Gmail and Calendar service
  shapes, replacing `service: Any` throughout, so mypy checks the API
  boundary instead of passing it vacuously.
- Testable core functions for every command group
  (`discover_senders`, `summarize_activity`, `organize_sender`,
  `export_inventory`, `export_details`, `export_calendars`,
  `export_upcoming`, `export_events`, `process_batch`), following the
  `archive_contact` pattern: Typer commands now only build the service
  and print, and cores can be called directly with a fake service.
- Export versioning: reports carry a `ToolkitVersion` frontmatter field
  and cached JSON payloads carry a namespaced `toolkit_version` key, so
  a future format change can tell old caches from new ones.
- Global `--verbose` flag (before the subcommand:
  `gmail-toolkit --verbose scrape ...`) enabling debug logging, including
  retry warnings and HTML-conversion fallbacks.
- A test asserting `__init__.py` and `pyproject.toml` agree on the
  version, so the hand-duplicated version cannot drift silently again.

### Changed

- All export writes (reports, cached sources, CSVs, label JSON) are
  atomic: temp file in the same directory plus rename, so a crash can no
  longer leave a truncated file that `restore` chokes on.
- Numeric CLI options are validated: negative `--max-results`,
  `--days`, `--limit`, `--batch-size`, or `--skip` now fail with a usage
  error instead of producing an empty export or an API traceback.
- Retry backoff adds up to 25% jitter, so clients that hit the same
  quota wall do not retry in lockstep.
- Dependencies now carry major-version upper bounds, and CI runs on
  Ubuntu and Windows across Python 3.10–3.13 (the Windows and 3.13 legs
  are verified by CI itself on the first run after push, not locally).
- Header flattening is now one shared helper (`headers_dict`): scrape
  and digest previously re-implemented it, and digest kept only the last
  duplicate header where parse joins duplicates. Behaviour change, in
  the direction of consistency: digest now joins duplicate headers too.
- `classify_message` no longer takes the `sender` argument it explicitly
  ignored (internal API only; reports are unchanged).
- Docstrings now record the deliberate decisions: Meeting-before-
  Notification precedence in classification (changing it is a breaking
  change), the tracking-pixel style heuristic's false-positive risk, and
  the first-`Received`-offset rule for timezones.
- Dead `_LABEL_COLUMNS` removed.

### Fixed

- `fetch_label_details` now skips transport failures (`OSError`) the
  same way it skipped API errors, matching its skip-tolerant claim; a
  per-request batch failure also gets a sequential retry before it is
  skipped for good.

## 2.1.1 — 2026-10-31

Staff-review fixes (P0) plus a rewritten README. No new commands, no
change to the export formats except the date handling below.

### Fixed

- `calendar upcoming` no longer writes every calendar's events to the
  `primary` CSV: without `--output` the path is now derived from the
  requested calendar id (`exports/calendar/events/<calendar-id>/events.csv`).
- `restore rebuild` no longer aborts the whole rebuild when a payload
  parses but breaks Markdown generation; that report is skipped and
  reported, as the command already promised for unparseable payloads.
- Messages with no parseable Date header are no longer stamped with the
  current time. Their reports say `Date: Unknown` and their export
  filenames use a `nodate` stem, so a filename never implies a date the
  payload did not carry.
- Pagination can no longer loop forever on a repeated page token, and a
  page larger than the requested budget no longer overshoots
  `--max-results`. Gmail message/label listing and Calendar event listing
  now share one pagination helper with both guards.
- A malformed brands JSON file now raises a `ValueError` naming the file
  and the parse error, instead of a bare `JSONDecodeError` traceback. A
  mistyped `--brands` path prints a warning and falls back to the built-in
  brands, instead of falling back silently.

### Added

- `batch process --brands`: batch runs can now use a custom brands file,
  like `archive` and `organize` already could.
- 5 new offline tests covering the fixes above — 56 tests total.

### Changed

- README rewritten: Description, Prerequisites, Installation, Local
  Development, and Deployment sections, corrected export-path and
  `--brands` documentation (the old README claimed `config/brands.json`
  was read by default; it is an example copy of the built-in defaults),
  a Mermaid architecture diagram, and commented placeholders for visuals
  to be captured from a throwaway account or synthetic fixtures — never
  from a real mailbox.

## 2.1.0 — 2026-10-28

Fold-in of the `ss-gmail` project's two capabilities the toolkit lacked:
the Gmail label inventory and Google Calendar exports. Everything else in
`ss-gmail` was already covered here (sender/message fetching, label
application via `batchModify`) or deliberately left behind (its Flask and
Django UIs, its broken imports and hardcoded paths, and its committed
mailbox data). The original `ss-gmail` zip/history must not be pushed.

### Added

- `gmail-toolkit labels inventory`: lists every Gmail label and writes the
  list response to `exports/labels/labels.json`, with a printed table
  including each label's message total.
- `gmail-toolkit labels details`: fetches every label's full detail, writes
  one JSON file per label plus `joined_label_details.json`, and skips (and
  counts) labels whose detail request fails instead of aborting.
- `gmail-toolkit calendar calendars|upcoming|events`: Calendar exports as
  CSV under `exports/calendar/` — every calendar, the next events on one
  calendar (bounded below by now), and every event of one calendar or all
  calendars (`--all`), following every page. Missing event fields become
  empty cells; all-day events use their `date` start/end.
- `calendar.readonly` scope and `get_calendar_service()` in `auth.py`,
  sharing the Gmail credential/token paths and refresh/re-auth handling.
  A token granted before this release needs deleting and a fresh sign-in
  before the first `calendar` command.
- 14 offline tests (fake Calendar service, fake label details, CLI
  end-to-end) — 51 tests total.

### Changed

- Auth internals factored into one `_authenticate()` helper shared by the
  Gmail and Calendar service builders; `get_gmail_service()` behaviour is
  unchanged.
- Project description and keywords now mention the label inventory and
  Calendar exports.

## 2.0.0 — 2026-10-27

Full modernization of the 1.0.0 Gmail Forensic Toolkit.

### Fixed

- **Forensic engine actually runs.** `process_email.py` defined
  `generate_forensic_markdown` and `convert_html_to_markdown` twice; the
  second, placeholder definitions shadowed the forensic ones, so every
  report was hardcoded to Email / Direct (1:1) / 0 tracking with no
  timezone, and dead code sat after a `return`. There is now one definition
  of each, the classifier / scanner / timezone code is called, and the dead
  copy is gone. Verified against a fixture: a meeting/security subject with
  a 1×1 pixel now reports Meeting, 1 pixel, 1 link, and `-0400`.
- **Dependencies match the imports.** `PyYAML` and `python-dateutil` are
  now declared (both were imported but missing from `requirements.txt`, so
  a fresh install failed). Unused `markdownify` is now actually used for
  HTML conversion; `python-dotenv`, `lxml`, `pandocfilters`, and
  `google-auth-httplib2` are dropped. `pandas` is dropped: sender counting
  and CSV output use the standard library.
- **No external `pandoc` binary.** HTML conversion is pure Python via
  `markdownify`, falling back to plain text. The old fallback returned raw
  HTML into Markdown reports on a non-zero pandoc exit.

### Changed

- Installable package: `src/gmail_toolkit/` with a `gmail-toolkit`
  console script and `python -m gmail_toolkit`. Python 3.10+.
- Gmail listing now follows every `nextPageToken` (scrape, archive,
  digest, organise all previously stopped at the first page), retries
  transient 429/5xx errors with backoff, and organising uses
  `batchModify` (one call per 1,000 messages) instead of one `modify` per
  message.
- `organize labels` gains `--dry-run` and `--limit`. Dry-run first: the
  command removes `INBOX` from matched messages.
- Exports are consistently relative to the working directory; archive
  collisions get a numeric suffix instead of overwriting. Plain-text
  sources are now cached alongside JSON and HTML.
- Auth honours `GMAIL_CREDENTIALS_FILE` / `GMAIL_TOKEN_FILE`, recovers
  from corrupt tokens and failed refreshes by re-authenticating, and
  writes the token file with `0600` permissions.
- Branding parses `Name <address>` senders, matches subdomains, and falls
  back to built-in defaults when no brands file is present.
- Classifier counts real recipients for Group scope; timezone extraction
  returns a name or numeric offset instead of a `tzoffset(...)` repr;
  tracking detection handles `1px` dimensions and hidden styles.
- CRLF endings normalised to LF. README rewritten as a landing page;
  the 1.0 README claimed MIT with no LICENSE file, said Python 3.7, and
  used a `yourusername` clone URL.
- Renamed from `ss-emailGmail` to `gmail-forensic-toolkit` before first
  push (repository, package, and README URLs only; the `gmail_toolkit`
  package and `gmail-toolkit` CLI names are unchanged).

### Added

- MIT LICENSE, `pyproject.toml`, hardened `.gitignore` (credentials and
  exports excluded), GitHub Actions CI (Python 3.10–3.12: ruff, mypy,
  pytest), and 37 offline tests covering parsing, classification,
  pagination, retries, CLI commands, and offline restore.

## 1.0.0 — 2026-07-21

Initial commit: Gmail Forensic Toolkit. Typer CLI with scrape, archive,
organise, batch, digest, and restore commands; forensic Markdown reports
with YAML frontmatter; brand-based label hierarchy.
