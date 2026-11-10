# Known issues

A running record of problems that are not fixed in code — server-side
failures, upstream bugs, and limits that affect use — so they are not
lost between sessions. When an issue is fixed, remove its entry here
(the fix itself is recorded in `CHANGELOG.md`); while it is open, the
entry holds what is known and what to do about it.

## Gmail filters list returns 503 for this account

- **Status:** Open — server-side, no toolkit workaround.
- **Observed:** 2026-11-09.
- **Symptom:** `gmail-toolkit filters list` cannot list filters, and
  the viewer Filters page stays empty. The
  `users.settings.filters.list` endpoint takes ~65 seconds to answer
  and then returns HTTP 503 "The service is currently unavailable"
  (`backendError`). The failure is persistent: it survived deleting
  a broken/malformed filter in the Gmail web UI and re-running
  `filters list` (2026-11-09 ~20:23, all three attempts 503), so the
  bad filter was not the cause. The Gmail web UI Filters page itself
  works (the filter was deleted there), so the filters data is
  readable — the failure is specific to the API endpoint for this
  account.
- **What the toolkit does:** since 2.32.1 the service timeout is
  120s (`Settings.http_timeout_seconds`), so the call waits long
  enough for the server's answer and surfaces the real 503 (which
  `execute_with_retry` retries) instead of timing out at 60s and
  looking like a network failure.
- **Why it is not a toolkit bug:** the authenticated labels list for
  the same account returns 829 KB in under a second, and the same
  filters call fails identically through the toolkit's wrapper and
  through plain httplib2 with a hand-built token. The transport, the
  token, and the auth wrapper are all fine; the filters endpoint
  itself fails for this account.
- **Impact:** `exports/filters/filters.json` cannot be written, and
  the viewer Filters page has nothing to show.
- **Next step:** retry `filters list` later; a 503 is Google's "try
  again later" and may clear on its own. There is no alternative API
  that lists filters. **Workaround (2.37.0):** save the Gmail web UI
  Filters page as a Markdown table and run
  `gmail-toolkit filters import filters.md` — it builds the same
  `exports/filters/filters.json` from that snapshot, so the viewer
  Filters page works now; a later successful `filters list`
  overwrites it with live data.
- **Diagnosis:** the scripts in `diagnostics/` isolated it layer by
  layer (transport, then auth, then the endpoint) — see
  `diagnostics/README.md` for the sequence and the results.

## Live operations not yet exercised

Not defects — steps that have never been run against a live account,
so they are unverified until they are:

- `organize apply` (the dry run was exercised; the live apply was
  not). Run `organize apply --dry-run` first, as in `WORKFLOW.md`.
- Live Gmail archive and Calendar export (`archive contact`,
  `archive recent`, `calendar export`). All prior work on this account
  was offline Takeout import; the only live API calls made so far are
  the labels list (works) and the filters list (503, above). The
  smallest first live archive run is `archive recent --limit 1
  --save-eml`: one newest message, skipped outright if it is already
  archived.
