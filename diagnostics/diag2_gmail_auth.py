"""Test the AUTHENTICATED Gmail API path, same stack as the toolkit.

Run from the project venv:  python diag2_gmail_auth.py

The first diagnostic proved the transport is fine: unauthenticated
httplib2 gets a 401 in 0.36s. The real `filters list` call is
authenticated and hits a different endpoint, so this tests those two
variables separately, using the saved token and googleapiclient's own
AuthorizedHttp wrapper:
  - authenticated labels list (same auth, different endpoint)
  - authenticated filters list (same auth, the endpoint that hangs)
Each call has a 30s timeout. The toolkit gives each attempt 60s and
all three failed, so anything over 30s here counts as hanging.
"""

import json
import time
from pathlib import Path

import httplib2
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp

TOKEN = Path("credentials/token.json")
TIMEOUT = 30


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
print("token scopes:", creds.scopes)
print("token valid:", creds.valid, "expired:", creds.expired)

http = AuthorizedHttp(creds, http=httplib2.Http(timeout=TIMEOUT))


def labels():
    resp, content = http.request(
        "https://gmail.googleapis.com/gmail/v1/users/me/labels", "GET"
    )
    return f"{resp.status} {len(content)} bytes"


timed("authenticated labels list", labels)


def filters():
    resp, content = http.request(
        "https://gmail.googleapis.com/gmail/v1/users/me/settings/filters", "GET"
    )
    data = json.loads(content)
    return f"{resp.status} {len(data.get('filter', []))} filter(s), {len(content)} bytes"


timed("authenticated filters list", filters)


def filters_plain():
    """Same endpoint, same token, but plain httplib2 with a hand-built
    Authorization header — bypasses the AuthorizedHttp wrapper."""
    if creds.expired:
        return "skipped: token expired (refresh it by re-running filters list)"
    h = httplib2.Http(timeout=TIMEOUT)
    resp, content = h.request(
        "https://gmail.googleapis.com/gmail/v1/users/me/settings/filters",
        "GET",
        headers={"Authorization": f"Bearer {creds.token}"},
    )
    data = json.loads(content)
    return f"{resp.status} {len(data.get('filter', []))} filter(s), {len(content)} bytes"


timed("authenticated filters list (plain httplib2)", filters_plain)
