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

creds = Credentials.from_authorized_user_file(str(TOKEN))
print("token valid:", creds.valid, "expired:", creds.expired)

http = AuthorizedHttp(creds, http=httplib2.Http(timeout=TIMEOUT))

total = 0
page = 1
page_token = None
while True:
    url = BASE if page_token is None else f"{BASE}?pageToken={page_token}"
    start = time.monotonic()
    resp, content = http.request(url, "GET")
    elapsed = time.monotonic() - start
    data = json.loads(content)
    keys = sorted(data.keys())
    count = len(data.get("filter", []))
    total += count
    print(
        f"page {page}: HTTP {resp.status} in {elapsed:.2f}s -> "
        f"{count} filter(s), top-level keys: {keys}"
    )
    next_token = data.get("nextPageToken")
    if next_token:
        print(f"  nextPageToken present: {next_token!r} — following it")
        page_token = next_token
        page += 1
        if page > 10:
            print("  stopped after 10 pages (safety cap)")
            break
    else:
        print("  no nextPageToken in this response")
        break

print(f"\nTotal filters returned by the API: {total} across {page} page(s)")
if page == 1 and "nextPageToken" not in keys:
    print(
        "Verdict: the API does NOT paginate for this account — it "
        "returns a single partial set. The toolkit is not missing "
        "pages; the API itself returns fewer filters than the web UI "
        "shows. Compare with a fresh web UI export (mailFilters.xml) "
        "for the complete count."
    )
else:
    print(
        "Verdict: the API DOES paginate (a nextPageToken appeared). "
        "The toolkit's single-call list_filters is missing the later "
        "pages and needs to follow pageToken."
    )
