# Diagnostics

One-off scripts used to isolate a live failure, layer by layer, so
the fix lands on the layer that actually failed instead of the one
guessed at. They are not part of the tool (nothing in `src/` imports
them, and they add no dependency); they are kept here as the evidence
trail for the issue in `KNOWN_ISSUES.md`. Run them from the project
root, in the project venv. They read `credentials/token.json` at
runtime and contain no secrets.

## The filters 503 (2026-11-09)

`gmail-toolkit filters list` kept failing, and the failure looked
like a network timeout. These three scripts isolated it, one
variable at a time:

1. `diag_gmail_api.py` — the transport. Times DNS, a raw
   `http.client` GET, an httplib2 GET, and raw IPv4/IPv6 connects to
   `gmail.googleapis.com`, all unauthenticated, 10s each. Result:
   everything answered in under a second (httplib2: 0.36s, 401 as
   expected with no token). The transport, DNS, IPv6, and any proxy
   were all fine.
2. `diag2_gmail_auth.py` — the auth and the endpoint. Loads the
   saved token, prints its scopes and validity, then times an
   authenticated labels list and an authenticated filters list, both
   through the toolkit's own `AuthorizedHttp` stack and through plain
   httplib2 with a hand-built token. Result: the token was valid with
   all four scopes, labels answered in 0.62s, and filters timed out
   at 30s through both stacks. Not the auth, not the wrapper — the
   filters endpoint itself.
3. `diag3_gmail_filters_slow.py` — slow or stuck? One filters call
   with a 300s timeout, plus a labels call as a control. Result:
   the filters call answered in 65s with HTTP 503 "The service is
   currently unavailable" (`backendError`). The server was slow *and*
   erroring; the toolkit's 60s timeout had been firing five seconds
   before the answer arrived, which is why it always looked like a
   network timeout.

The fix that followed (2.32.1) raised the service timeout to 120s
(`Settings.http_timeout_seconds`), so the real 503 surfaces and the
existing retry can work on it, instead of the timeout masking it.
The 503 itself is server-side for the account and persists — see
`KNOWN_ISSUES.md`.

## The incomplete filters list (2026-11-10)

The 503 cleared once the filter count dropped below 1,000, but the
live list returns only 346 filters while a web UI export taken right
after shows 999. The documentation says the endpoint does not
paginate, so the question is whether the toolkit is missing pages
or the API is returning a partial set:

4. `diag4_gmail_filters_pagination.py` — the pagination test. Calls
   the filters list, prints the raw response's top-level keys
   (especially whether `nextPageToken` is present), and follows a
   token page by page if one ever appears, then gives a verdict:
   pagination, or a partial set. Run it on the live account to
   settle the question empirically instead of trusting the
   documentation. The workaround (2.42.0) is `filters import
   mailFilters.xml`, which reads the web UI's complete XML export
   into `exports/filters/filters.json` for the viewer.
