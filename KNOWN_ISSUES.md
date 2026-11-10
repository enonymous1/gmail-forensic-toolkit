# Known issues

A running record of problems that are not fixed in code — server-side
failures, upstream bugs, and limits that affect use — so they are not
lost between sessions. When an issue is fixed, remove its entry here
(the fix itself is recorded in `CHANGELOG.md`); while it is open, the
entry holds what is known and what to do about it.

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
