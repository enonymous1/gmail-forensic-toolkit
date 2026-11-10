"""Does the filters endpoint paginate, or return a partial set?

Run from the project venv:  python diagnostics/diag4_gmail_filters_pagination.py

The live ``gmail-toolkit filters list`` now succeeds (the 503 cleared
once the filter count dropped below 1,000), but it returns only 346
filters while a web UI export taken right after shows 999. The
documentation says ``users.settings.filters.list`` does not paginate
(``ListFiltersResponse`` has no ``nextPageToken`` in Google's
discovery document), so the toolkit reads the single ``filter`` array
and stops. This script tests that claim against the real endpoint:
it calls the filters list, prints the raw response's top-level keys
— especially whether ``nextPageToken`` is present — and, if a token
ever appears, follows it page by page and counts every filter it
returns. If no token appears and the count stays at 346, the API
itself is returning a partial set, not the toolkit missing pages.

The endpoint is intermittent for this account (it has 503'd again
after the one successful 346-filter run), so a single error response
says nothing about pagination: the script retries a 503 up to 3
times, and only gives a pagination verdict on a successful (HTTP
200) response. An error response is reported as inconclusive.
"""

import json
import time
from pathlib import Path

import httplib2
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp

TOKEN = Path("credentials/token.json")
BASE = "https://gmail.googleapis.com/gmail/v1/users/me/settings/filters"
TIMEOUT = 120
MAX_ATTEMPTS = 3


def fetch_page(http: AuthorizedHttp, page_token: str | None) -> dict:
    """One filters-list call; retries a 503 up to MAX_ATTEMPTS times.

    Returns the parsed JSON response. Raises RuntimeError if every
    attempt errored, so the caller can report it as inconclusive
    instead of judging pagination off an error body.
    """
    url = BASE if page_token is None else f"{BASE}?pageToken={page_token}"
    last_error: str | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        start = time.monotonic()
        resp, content = http.request(url, "GET")
        elapsed = time.monotonic() - start
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            data = {}
        keys = sorted(data.keys()) if isinstance(data, dict) else []
        print(
            f"  attempt {attempt}/{MAX_ATTEMPTS}: HTTP {resp.status} "
            f"in {elapsed:.2f}s, top-level keys: {keys}"
        )
        if resp.status == 200 and isinstance(data, dict):
            return data
        error = data.get("error", {}) if isinstance(data, dict) else {}
        last_error = (
            f"HTTP {resp.status} "
            f"{error.get('message', '') or '(no error message)'}"
        )
        if attempt < MAX_ATTEMPTS:
            time.sleep(1.0 * attempt)
    raise RuntimeError(f"endpoint kept erroring: {last_error}")


creds = Credentials.from_authorized_user_file(str(TOKEN))
print("token valid:", creds.valid, "expired:", creds.expired)
print(f"client timeout: {TIMEOUT}s per call (the server may answer sooner)")

http = AuthorizedHttp(creds, http=httplib2.Http(timeout=TIMEOUT))

total = 0
page = 1
page_token: str | None = None
saw_next_page_token = False
try:
    while True:
        print(f"page {page}:")
        data = fetch_page(http, page_token)
        count = len(data.get("filter", []))
        total += count
        print(f"  {count} filter(s) on this page")
        next_token = data.get("nextPageToken")
        if next_token:
            saw_next_page_token = True
            print(f"  nextPageToken present: {next_token!r} — following it")
            page_token = next_token
            page += 1
            if page > 10:
                print("  stopped after 10 pages (safety cap)")
                break
        else:
            print("  no nextPageToken in this response")
            break
except RuntimeError as exc:
    print(f"\nInconclusive: {exc}")
    print(
        "The endpoint errored, so pagination cannot be judged from "
        "this run. The 503 is intermittent for this account — retry "
        "later, or use the web UI export (mailFilters.xml) as the "
        "complete filter list."
    )
    raise SystemExit(1)

print(f"\nTotal filters returned by the API: {total} across {page} page(s)")
if saw_next_page_token:
    print(
        "Verdict: the API DOES paginate (a nextPageToken appeared). "
        "The toolkit's single-call list_filters is missing the later "
        "pages and needs to follow pageToken."
    )
else:
    print(
        "Verdict: the API does NOT paginate for this account — it "
        "returns a single partial set. The toolkit is not missing "
        "pages; the API itself returns fewer filters than the web UI "
        "shows. Compare with a fresh web UI export (mailFilters.xml) "
        "for the complete count."
    )
