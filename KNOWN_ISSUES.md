# Known issues

A running record of problems that are not fixed in code — server-side
failures, upstream bugs, and limits that affect use — so they are not
lost between sessions. When an issue is fixed, remove its entry here
(the fix itself is recorded in `CHANGELOG.md`); while it is open, the
entry holds what is known and what to do about it.

## Gmail API filters list returns only a subset of the account's filters

- **Status:** Open — server-side, no toolkit workaround.
- **Observed:** 2026-11-10.
- **Symptom:** `gmail-toolkit filters list` succeeds (the 503 cleared
  once the filter count dropped below 1,000) but writes only **346**
  filters to `exports/filters/filters.json`, while a web UI export
  (`mailFilters.xml`) taken immediately after shows **999** filters.
  Every one of the 346 is in the web UI set, so the API is returning
  a subset: **653 filters exist in Gmail but are not listed by the
  API**. The omitted filters are ordinary filters (they apply
  existing brand/category labels — only 4 of the 610 checked name a
  label absent from the labels inventory), so it is not a deleted
  label causing the omission.
- **Why it is not a toolkit bug:** the API does not paginate — the
  `ListFiltersResponse` schema in Google's discovery document has
  only a `filter` array, no `nextPageToken` — so the toolkit is not
  missing pages; the API itself returns the partial set.
  **Confirmed live 2026-11-10** by
  `diagnostics/diag4_gmail_filters_pagination.py` (2.42.1): HTTP 200
  in 33.17s, 360 filters on the single page, no nextPageToken —
  verdict "the API does NOT paginate for this account". The count
  grows between runs (346, then 360, then 375), and each run is a
  superset of the previous one — the 375-filter run contains all
  342 distinct criteria from the 346-filter run, plus 28 more — so
  the endpoint returns a growing partial set, not a different random
  subset each time.
- **Impact:** the viewer Filters page shows only the 346 the API
  returns, not the full 999. The web UI export is the complete,
  authoritative filter list.
- **Workaround (2.42.0):** `gmail-toolkit filters import
  mailFilters.xml` reads the web UI's own XML export into
  `exports/filters/filters.json`, so the viewer shows all 999. Run
  it after each web UI export to keep the viewer current; a later
  `filters list` overwrites it with the API's (partial) list.
  There is no alternative API that lists the missing filters.
- **Reported to Google:** an existing report of the same issue,
  [155571081](https://issuetracker.google.com/issues/155571081)
  ("Filter list API incomplete results", May 2020, >600 filters
  returning only 500–600), was closed as "Won't Fix (Not
  Reproducible)" after Google could not reproduce it on their test
  account. **2026-11-10:** Justin added a new reproduction as
  comment #10 on that issue (999 in the web UI, 346 → 360 → 375
  via the API, superset pattern, no `nextPageToken`, 1,390 →
  999 history, time-limit hypothesis). A comment on a closed
  issue does not automatically reopen it, so a **new issue** was
  filed the same day: [584383498](https://issuetracker.google.com/issues/584383498)
  ("Gmail API users.settings.filters.list returns only a partial
  subset of filters (no pagination)"), referencing 155571081 as
  the prior report. Draft kept in
  `diagnostics/gmail-filters-issue-report.md`.

## Gmail API can refuse to delete a user label (HTTP 400 failedPrecondition)

- **Status:** Open — server-side, cause unknown; the toolkit now
  survives it (2.48.0).
- **Observed:** 2026-11-11, during the live delete leg.
- **Symptom:** `labels.delete` on `Games/Epic Games
  <noreply@github.com>` (a plain user label, 1 message) returned
  HTTP 400 failedPrecondition and aborted the apply. Ruled out:
  no filter references the label (checked the fresh web UI
  export, the corrected import file, and the post-import export,
  exact and case-insensitive); it is not a system label; it has
  no child labels. Gmail's reason for refusing this label is
  unknown.
- **Impact:** before 2.48.0 the apply aborted on the first such
  label. From 2.48.0 a delete (or rename, or create) that fails
  with HTTP 400 or 404 is logged as a skip and the run continues;
  the label stays, listed in the terminal summary, and can be
  deleted in the web UI or retried later.

## Live operations not yet exercised

Not defects — steps that have never been run against a live account,
so they are unverified until they are:

- `organize apply` (the dry run was exercised; the live apply was
  not). Run `organize apply --dry-run` first, as in `WORKFLOW.md`.
- Live Gmail archive and Calendar export (`archive contact`,
  `archive recent`, `calendar export`). All prior work on this account
  was offline Takeout import; the live API calls made so far are the
  labels list and the filters list (both work now — the filters 503
  cleared once the filter count dropped below 1,000; see
  `CHANGELOG.md`). The smallest first live archive run is
  `archive recent --limit 1 --save-eml`: one newest message, skipped
  outright if it is already archived.
