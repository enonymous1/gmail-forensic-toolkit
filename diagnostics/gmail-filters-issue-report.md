# Gmail API filters list — bug report draft

File this on Google Issue Tracker
(https://issuetracker.google.com) under the Gmail API
component. Search first for an existing report of the same issue —
if one exists, star it and add this evidence as a comment instead
of filing a duplicate. Also worth a reply to the existing forum
thread, which describes the same problem:
https://discuss.google.dev/t/gmail-api-returns-incomplete-filter-list/351672

No account identifiers, filter contents, or label names are in
this draft — only counts and the diagnostic evidence.

The draft follows the Issue Tracker template's structure
(Description / Code / Output / Steps). The "Before opening a new
issue" line at the top of the template is guidance, not content —
delete it when filing (the search was already done: issue
155571081 is the prior report, referenced below).

---

**Title:** Gmail API users.settings.filters.list returns only a
partial subset of filters (no pagination)

### Description

`GET /gmail/v1/users/me/settings/filters` returns only a fraction
of the filters on the account, and the subset grows between calls.
The web UI (Settings → Filters) shows the complete set. The
response schema has no `nextPageToken`, so this is not a pagination
issue — the endpoint itself returns a partial set.

**Prior report:** issue
[155571081](https://issuetracker.google.com/issues/155571081)
("Filter list API incomplete results", May 2020) describes the
same behaviour and was closed as "Won't Fix (Not Reproducible)"
after Google could not reproduce it on their test account. This
report re-opens it with new reproduction evidence from 2026.

**Evidence that it is not pagination:** the `ListFiltersResponse`
schema in the Gmail discovery document
(`https://www.googleapis.com/discovery/v1/apis/gmail/v1/rest`)
contains only a `filter` array — there is no `nextPageToken` field
(unlike `ListMessagesResponse`, which has one). A live diagnostic
that follows `nextPageToken` if present confirms the single
response carries no token and the total is the partial count.

**Evidence that it is not the filters themselves:**

- The omitted filters are ordinary filters applying existing
  labels (checked: only 4 of 610 checked name a label absent from
  the label inventory), so it is not a deleted-label or
  malformed-filter cause.
- The account originally held 1,390 filters — over Google's
  stated limit of 1,000 filters per account — and at that count
  the endpoint returned HTTP 503 `backendError` on every attempt.
  Reducing the count to 999 (under the limit) cleared the 503,
  but the partial-list behaviour persists at 999 filters.
- This is not a newly built filter set the endpoint is still
  catching up with: the large set has existed on this account for
  a long period of time. The filters the API omits are long-standing
  ones, not recent additions awaiting propagation.
- The same pattern was reported by another user on the Google
  Developer forums (2026-04-20): "Gmail API returns incomplete
  filter list" — their API call returned ~600 of ~800 filters,
  then fewer after they trimmed to ~350.

**Suspected cause (hypothesis, not confirmed):** our best guess
is a server-side time or work limit on the filters-list path. The
evidence pointing that way:

- The endpoint is slow: ~33s for a 200 with 360 filters, ~65s
  before a 503 at 1,390 filters. A list call taking half a minute
  is doing expensive per-filter work.
- It returns a 200 with a partial set rather than an error, which
  fits a path that returns whatever it has assembled when an
  internal deadline is reached, instead of failing outright.
- The partial set grows between calls (346 → 360 → 375) and each
  run is a superset of the previous one. That fits a stable
  processing order with a cutoff that moves: on a faster or
  less-loaded run the server gets further through the list before
  the deadline, so it returns more, and everything from the
  earlier run is included because the order is stable.
- At 1,390 filters the endpoint could not return even a partial
  set within its limits and errored with a 503 instead.

This is a hypothesis from the observed behaviour, not a confirmed
root cause — the server-side implementation is not visible to us.

### Code

```
from googleapiclient.discovery import build

service = build("gmail", "v1", credentials=creds)
result = service.users().settings().filters().list(userId="me").execute()
print(len(result.get("filter", [])))  # 346, 360, or 375 — not 999
```

### Output

Expected: the `filter` array contains all filters on the account
(999 in this case), matching the web UI.

Actual: the `filter` array contains only a subset:

- Run 1 (2026-11-10): 346 filters.
- Run 2 (2026-11-10): 360 filters.
- Run 3 (2026-11-10): 375 filters.

Every returned filter is present in the web UI set, so the API is
returning a subset, not a different set. The count grows between
runs and each run is a superset of the previous one (the 375-filter
run contains all 342 distinct criteria from the 346-filter run,
plus 28 more).

Environment: Gmail API v1, `users.settings.filters.list`, OAuth
2.0 with the `gmail.settings.basic` scope. Client: Python,
google-api-python-client, `httplib2` with a 120s timeout (the
server answers in ~33s with HTTP 200, so this is not a client
timeout).

### Steps

- In the Gmail web UI, open Settings → See all settings → Filters
  and Blocked Addresses. Note the total filter count (e.g. 999).
- Call `users.settings.filters.list` (userId "me") with an OAuth
  token carrying the `gmail.settings.basic` scope.
- Count the entries in the `filter` array in the response.
