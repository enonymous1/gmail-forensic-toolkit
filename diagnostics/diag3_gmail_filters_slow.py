"""Does the filters endpoint EVER answer? One call, 5-minute timeout.

Run from the project venv:  python diag3_gmail_filters_slow.py

The authenticated labels list returns 829KB in 0.62s, but the filters
list times out at 30s and at 60s (the toolkit's budget). Either the
server is slow to build the list for this account, or it never
answers. This makes a single filters call with a 300s timeout and
reports how long it actually took — or that it never came back.
Also re-runs the labels list as a control, to confirm the token is
still good. Takes up to ~5 minutes if the filters call stalls.
"""

import json
import time
from pathlib import Path

import httplib2
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp

TOKEN = Path("credentials/token.json")
TIMEOUT = 300


def timed(name, fn):
    start = time.monotonic()
    try:
        result = fn()
        print(f"{name}: OK in {time.monotonic() - start:.2f}s -> {result}")
    except Exception as exc:  # noqa: BLE001 - diagnostic, report everything
        print(
            f"{name}: FAILED in {time.monotonic() - start:.2f}s"
            f" -> {type(exc).__name__}: {exc}"
        )


creds = Credentials.from_authorized_user_file(str(TOKEN))
print("token valid:", creds.valid, "expired:", creds.expired)

http = AuthorizedHttp(creds, http=httplib2.Http(timeout=TIMEOUT))


def labels():
    resp, content = http.request(
        "https://gmail.googleapis.com/gmail/v1/users/me/labels", "GET"
    )
    return f"{resp.status} {len(content)} bytes"


timed("authenticated labels list (control)", labels)


def filters():
    resp, content = http.request(
        "https://gmail.googleapis.com/gmail/v1/users/me/settings/filters", "GET"
    )
    data = json.loads(content)
    return f"{resp.status} {len(data.get('filter', []))} filter(s), {len(content)} bytes"


print("calling filters list (up to 300s) ...", flush=True)
timed("authenticated filters list", filters)
