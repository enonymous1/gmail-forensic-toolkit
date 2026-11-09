"""Diagnose why the Gmail API hangs from Python while curl answers fast.

Run from the project venv:  python diag_gmail_api.py

curl proves gmail.googleapis.com answers in ~0.1s, so the stall is in
Python's transport, not the network. This times each layer separately
so we can see which one hangs:
  - DNS (and whether IPv6 is returned first)
  - a raw http.client GET (Python's socket/ssl, no httplib2)
  - an httplib2 GET (the transport googleapiclient uses)
  - a raw IPv4 and a raw IPv6 TCP connect
If http.client works but httplib2 hangs, it is httplib2. If both hang,
it is Python's socket/ssl layer (or something intercepting Python).
Each test has a 10s timeout, so the whole script finishes in ~1 min.
"""

import http.client
import os
import socket
import time

HOST = "gmail.googleapis.com"
PATH = "/gmail/v1/users/me/labels"
TIMEOUT = 10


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


print(
    "proxy env:",
    {
        key: os.environ[key]
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "http_proxy",
            "https_proxy",
            "NO_PROXY",
            "no_proxy",
        )
        if os.environ.get(key)
    },
)


def dns():
    infos = socket.getaddrinfo(HOST, 443, proto=socket.IPPROTO_TCP)
    return [(family, sockaddr[0]) for family, _, _, _, sockaddr in infos]


timed("DNS getaddrinfo", dns)


def raw_http_client():
    conn = http.client.HTTPSConnection(HOST, 443, timeout=TIMEOUT)
    conn.request("GET", PATH)
    resp = conn.getresponse()
    body = resp.read(200)
    return f"{resp.status} {resp.reason} body={body[:60]!r}"


timed("http.client GET (no auth)", raw_http_client)


def httplib2_get():
    import httplib2

    h = httplib2.Http(timeout=TIMEOUT)
    resp, content = h.request(f"https://{HOST}{PATH}", "GET")
    return f"{resp.status} {resp.reason} body={content[:60]!r}"


timed("httplib2 GET (no auth)", httplib2_get)


def ipv4_connect():
    infos = socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)
    ip = infos[0][4][0]
    sock = socket.create_connection((ip, 443), timeout=TIMEOUT)
    sock.close()
    return f"connected to {ip}"


timed("raw IPv4 connect", ipv4_connect)


def ipv6_connect():
    infos = socket.getaddrinfo(HOST, 443, socket.AF_INET6, socket.SOCK_STREAM)
    if not infos:
        return "no IPv6 address"
    ip = infos[0][4][0]
    sock = socket.create_connection((ip, 443), timeout=TIMEOUT)
    sock.close()
    return f"connected to {ip}"


timed("raw IPv6 connect", ipv6_connect)
