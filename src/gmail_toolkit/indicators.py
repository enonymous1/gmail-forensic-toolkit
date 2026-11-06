"""Structured forensic indicators extracted from a parsed message.

The extraction is stdlib-only (``re``, ``urllib.parse``, ``hashlib``,
``ipaddress``) and works on the bodies, headers, and attachments a
``ParsedMboxMessage`` already carries — no new dependency, no extra
fetching. It is the ``eml_parser`` idea (indicator-rich output) built
the toolkit's way: the same values land in the report frontmatter
(``Urls``/``Domains``/``IPs``/``AttachmentSha256``) and in the index
(schema v5), so they are pivotable without re-reading the ``.mbox``.

Scope notes, so a missing indicator is understood rather than
mistaken for a bug:

- URLs come from plain-text bodies, from ``href``/``src`` attributes
  in the (sanitized) HTML body, and from the raw headers
  (``List-Unsubscribe`` and friends). Only ``http``/``https`` count;
  ``mailto:`` and relative links are not web indicators.
- Domains are the lowercased hosts of those URLs (port stripped,
  ``www.`` kept: the exact host is the evidence).
- IPs are IPv4 literals and bracketed IPv6 literals found in the raw
  headers (the Received chain), the plain body, and the HTML body.
  They are validated with ``ipaddress`` (so ``999.1.1.1`` and version
  numbers shaped like ``1.2.3.4`` that fail validation are dropped —
  but a genuine-looking ``1.2.3.4`` that *is* a valid address is kept
  even when it is really a version number; extraction is
  recall-oriented, and the index lets the investigator filter).
- Attachment hashes are SHA-256 over the decoded bytes the parser
  already holds. Only the first HTML part is covered: the parser
  keeps only it as ``body_html``, so URLs in a later HTML part are
  not seen (the same limitation as the report body).
"""

from __future__ import annotations

import hashlib
import html as html_lib
import ipaddress
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from .mbox_parser import AttachmentMeta, ParsedMboxMessage

_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_HREF_RE = re.compile(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_BRACKET_RE = re.compile(r"\[([0-9A-Fa-f:]+)\]")


def sha256_hex(data: bytes) -> str:
    """SHA-256 hex digest of *data* (the one hash the toolkit uses)."""
    return hashlib.sha256(data).hexdigest()


def _clean_url(raw: str) -> str:
    """Strip trailing punctuation a regex sweep picked up.

    HTML entities are unescaped once, here, so a URL written as
    ``?a=1&amp;b=2`` (in an attribute or in text) comes out as
    ``?a=1&b=2`` — and the bare-URL sweep and the attribute sweep
    agree on the same string instead of producing both spellings.
    A trailing closer (``)``, ``]``, ``}``) is stripped only when it
    has no matching opener, so balanced parens in a path (Wikipedia
    article titles) survive.
    """
    url = html_lib.unescape(raw).rstrip(".,;:!?")
    for closer, opener in ((")", "("), ("]", "["), ("}", "{")):
        while url.endswith(closer) and url.count(opener) < url.count(closer):
            url = url[:-1].rstrip(".,;:!?")
    return url


def extract_urls(*texts: str) -> list[str]:
    """Unique ``http``/``https`` URLs in *texts*, sorted.

    Bare URLs in plain text and ``href``/``src`` attribute values in
    HTML are both collected (HTML entities in an attribute are
    unescaped first, so ``&amp;`` becomes ``&``).
    """
    found: set[str] = set()
    for text in texts:
        if not text:
            continue
        for match in _URL_RE.finditer(text):
            url = _clean_url(match.group(0))
            if url:
                found.add(url)
        for match in _HREF_RE.finditer(text):
            href = match.group(1).strip()
            if href.lower().startswith(("http://", "https://")):
                url = _clean_url(href)
                if url:
                    found.add(url)
    return sorted(found)


def extract_domains(urls: list[str]) -> list[str]:
    """Unique lowercased hosts of *urls* (port stripped), sorted."""
    domains: set[str] = set()
    for url in urls:
        try:
            host = urlparse(url).hostname
        except ValueError:
            continue
        if host:
            domains.add(host.lower())
    return sorted(domains)


def extract_ips(*texts: str) -> list[str]:
    """Unique IP literals in *texts*, sorted.

    IPv4 literals are matched and validated; IPv6 only in its
    bracketed form (``[2001:db8::1]``, the Received-header form).
    """
    found: set[str] = set()
    for text in texts:
        if not text:
            continue
        for match in _IPV4_RE.finditer(text):
            try:
                found.add(str(ipaddress.IPv4Address(match.group(0))))
            except ValueError:
                continue
        for match in _IPV6_BRACKET_RE.finditer(text):
            try:
                found.add(str(ipaddress.IPv6Address(match.group(1))))
            except ValueError:
                continue
    return sorted(found)


def attachment_sha256(attachments: list[AttachmentMeta]) -> list[str]:
    """One ``name (sha256: <hex>)`` string per attachment, in order."""
    return [
        f"{a.filename or '(unnamed)'} (sha256: {sha256_hex(a.data)})"
        for a in attachments
    ]


@dataclass(frozen=True)
class Indicators:
    """The structured indicators of one message."""

    urls: list[str]
    domains: list[str]
    ips: list[str]
    attachment_sha256: list[str]


def extract_indicators(parsed: ParsedMboxMessage) -> Indicators:
    """Indicators for a parsed message (bodies, headers, attachments)."""
    urls = extract_urls(parsed.body_plain, parsed.body_html, parsed.raw_headers)
    return Indicators(
        urls=urls,
        domains=extract_domains(urls),
        ips=extract_ips(parsed.raw_headers, parsed.body_plain, parsed.body_html),
        attachment_sha256=attachment_sha256(parsed.attachments),
    )
