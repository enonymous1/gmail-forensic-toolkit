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
  itself varies between runs (346, then 360), while the web UI
  export holds 999, so the API returns a different partial subset
  each time rather than a fixed first page.
- **Impact:** the viewer Filters page shows only the 346 the API
  returns, not the full 999. The web UI export is the complete,
  authoritative filter list.
- **Workaround (2.42.0):** `gmail-toolkit filters import
  mailFilters.xml` reads the web UI's own XML export into
  `exports/filters/filters.json`, so the viewer shows all 999. Run
  it after each web UI export to keep the viewer current; a later
  `filters list` overwrites it with the API's (partial) list.
  There is no alternative API that lists the missing filters.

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
