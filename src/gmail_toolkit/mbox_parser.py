"""Parse Google Takeout ``.mbox`` messages for the forensic pipeline.

Adapted from the companion mbox-explorer project's ``parser.py`` (same
author). The decoding rules are unchanged — RFC 2047 headers, charset
fallbacks, sanitized HTML — but the output is the toolkit's message
shape instead of a database row, so an imported message flows through
the same classification, tracking scan, branding, and Markdown
generation as an API-archived one.

Deliberate differences from the explorer:
- No database: attachment bytes are retained on the parsed message
  (not written by this module) so the importer can extract them when
  asked; by default it still records only metadata. The explorer
  extracts by default; the toolkit does not.
- Dates stay as datetimes (or ``None``), matching ``EmailData``: a
  missing or unparseable Date is never replaced with "now".
- This module never raises on bad input if it can help it: a corrupt
  charset, a missing header, or a malformed date degrades to a safe
  fallback, so the importer can log the message and keep going.
"""

from __future__ import annotations

import base64
import csv
import io
import mailbox
import re
import warnings
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import datetime
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

from .dates import parse_date_header

# Charsets to try, in order, when the declared charset fails or is absent.
_FALLBACK_CHARSETS = ("utf-8", "windows-1252", "iso-8859-1")

_UNSAFE_ATTRS = re.compile(r"^on", re.IGNORECASE)


@dataclass
class AttachmentMeta:
    """Metadata for one attachment part, plus its bytes for extraction.

    The bytes are decoded once here and held for the message being
    processed, so the importer can write them without re-walking the
    message. Peak memory is one message's attachments, never the file:
    the file itself still streams.
    """

    filename: str | None
    content_type: str
    size_bytes: int
    data: bytes = b""
    # The MIME Content-ID (bare, without angle brackets) when this part
    # is referenced by cid: in the HTML body; None for plain attachments.
    content_id: str | None = None


@dataclass
class ParsedMboxMessage:
    """One parsed mbox message, ready to map onto ``EmailData``."""

    message_id: str | None
    subject: str
    sender: str
    sender_address: str
    date: datetime | None
    date_header: str
    body_plain: str
    body_html: str
    headers: dict[str, Any]
    raw_headers: str
    attachments: list[AttachmentMeta] = field(default_factory=list)
    # Inline images referenced by cid: in the HTML body, keyed by the
    # bare Content-ID (lowercased, without angle brackets). These are
    # not user attachments and are not extracted by the importer; the
    # viewer resolves them into data: URIs for the HTML preview.
    inline_images: dict[str, AttachmentMeta] = field(default_factory=dict)


def decode_header_value(value: str | None) -> str:
    """Decode RFC 2047 encoded-words (``=?UTF-8?B?...?=``) to str."""
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _format_addresses(value: str | None) -> str:
    """Normalise an address header to 'Name <a@b>, Name2 <c@d>'."""
    decoded = decode_header_value(value)
    if not decoded:
        return ""
    formatted = []
    for name, addr in getaddresses([decoded]):
        if addr and name:
            formatted.append(f"{name} <{addr}>")
        elif addr:
            formatted.append(addr)
        elif name:
            formatted.append(name)
    return ", ".join(formatted)


def _first_address(value: str | None) -> str:
    """Return the first bare address in *value*, or "" when there is none."""
    decoded = decode_header_value(value)
    for _name, addr in getaddresses([decoded]) if decoded else []:
        if addr:
            return addr
    return ""


def decode_payload(part: Message) -> bytes:
    """Return a part's decoded bytes, or b'' for a container/no payload."""
    try:
        payload = part.get_payload(decode=True)
    except Exception:
        return b""
    if isinstance(payload, bytes):
        return payload
    if payload is None:
        # Non-encoded single-part body: re-encode the str payload.
        raw = part.get_payload()
        if isinstance(raw, str):
            return raw.encode("utf-8", errors="replace")
    return b""


def decode_text(payload: bytes, charset: str | None) -> str:
    """Decode bytes, falling back through common charsets, never raising."""
    candidates = []
    if charset:
        candidates.append(charset)
    candidates.extend(c for c in _FALLBACK_CHARSETS if c not in candidates)
    for name in candidates:
        try:
            return payload.decode(name)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", errors="replace")


def sanitize_html(html: str) -> str:
    """Strip active content from HTML so it is safe to render and convert.

    Removes script/style/iframe/object/embed/form/base/link/meta/title
    tags, ``on*`` event attributes, and ``javascript:`` / ``data:``
    URLs. This is defence in depth: the report generator converts HTML
    to Markdown and never emits raw HTML, but a report must not carry
    active content in the first place.
    """
    # Mail HTML is often an XML document (an Atom feed, an automated
    # XML payload) carried as the HTML part. The HTML parser handles
    # it; the warning is noise — and on a multi-gigabyte import it
    # floods the console, three times per message.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(html, "html.parser")
    for tag in soup(
        [
            "script",
            "style",
            "iframe",
            "object",
            "embed",
            "form",
            "base",
            "link",
            "meta",
            "title",
        ]
    ):
        tag.decompose()
    for tag in soup.find_all(True):
        for attr in list(tag.attrs):
            if _UNSAFE_ATTRS.match(attr):
                del tag.attrs[attr]
            elif attr in ("href", "src"):
                val = str(tag.attrs[attr]).strip().lower()
                if val.startswith(("javascript:", "data:text/html", "vbscript:")):
                    del tag.attrs[attr]
    return str(soup)


def html_to_text(html: str) -> str:
    """Best-effort plain text from HTML, collapsing all whitespace.

    This text is a fallback for HTML-only messages; the rendered HTML
    body is kept separately in ``body_html``.
    """
    text = BeautifulSoup(html, "html.parser").get_text(" ")
    return " ".join(text.split())


# Placeholder size when an image carries no width/height of its own.
_PLACEHOLDER_DEFAULT = (200, 120)

# Inline images larger than this are not inlined into the preview;
# they become placeholders instead, so one huge image cannot bloat
# the page with megabytes of base64.
_PREVIEW_MAX_INLINE_BYTES = 2_000_000

_DIMENSION_RE = re.compile(r"(width|height)\s*:\s*(\d+)\s*(?:px)?", re.IGNORECASE)


def _preview_image_size(img: Any) -> tuple[int, int]:
    """Width/height for a preview placeholder, from the img's own size.

    The ``width``/``height`` attributes win; otherwise the inline
    style's pixel sizes; otherwise a default box. Percentage sizes
    are not usable as a fixed box, so they fall back to the default.
    """
    width = height = None
    for attr, name in (("width", "width"), ("height", "height")):
        raw = str(img.get(attr, "") or "").strip()
        if raw.isdigit():
            if name == "width":
                width = int(raw)
            else:
                height = int(raw)
    style = str(img.get("style", "") or "")
    for match in _DIMENSION_RE.finditer(style):
        value = int(match.group(2))
        if match.group(1).lower() == "width" and width is None:
            width = value
        elif match.group(1).lower() == "height" and height is None:
            height = value
    default_w, default_h = _PLACEHOLDER_DEFAULT
    return width or default_w, height or default_h


def _placeholder_label(img: Any, src: str) -> str:
    """Visible text for a placeholder: the alt text, else a name."""
    alt = str(img.get("alt", "") or "").strip()
    if alt:
        return alt
    # A filename from the src is more informative than a bare "Image".
    tail = src.rsplit("/", 1)[-1].strip()
    if tail and tail.lower() not in ("", "cid:"):
        return tail
    return "Image"


def prepare_preview_html(
    html: str,
    inline_images: dict[str, AttachmentMeta],
    *,
    max_inline_bytes: int = _PREVIEW_MAX_INLINE_BYTES,
) -> str:
    """Make sanitized HTML ready for the sealed preview.

    Embedded images referenced by ``cid:`` are resolved to ``data:``
    URIs from *inline_images* (keyed by bare Content-ID), so they
    display under the preview's ``img-src data:`` policy. Anything
    that still cannot display — an external image (blocked by that
    policy, so no tracking pixel fires) or a ``cid:`` with no matching
    part — is replaced by a greyed-out box sized from the image's own
    width/height, carrying its alt text, so the layout still reads.
    Images larger than *max_inline_bytes* become placeholders instead
    of megabytes of base64. ``data:`` images already in the HTML are
    left alone; they load as-is.
    """
    data_uris: dict[str, str] = {}
    for content_id, meta in inline_images.items():
        if not meta.data or len(meta.data) > max_inline_bytes:
            continue
        if not meta.content_type.lower().startswith("image/"):
            continue
        encoded = base64.b64encode(meta.data).decode("ascii")
        data_uris[content_id.lower()] = f"data:{meta.content_type};base64,{encoded}"

    soup = BeautifulSoup(html, "html.parser")
    for img in soup.find_all("img"):
        src = str(img.get("src", "") or "").strip()
        lowered = src.lower()
        if lowered.startswith("cid:"):
            cid = lowered[4:].strip().strip("<>").strip()
            uri = data_uris.get(cid)
            if uri is not None:
                img["src"] = uri
                continue
            reason = "Embedded image unavailable"
        elif lowered.startswith(("http://", "https://")):
            reason = "External image blocked by the preview policy"
        elif lowered.startswith("data:"):
            continue
        else:
            reason = "Image unavailable"
        width, height = _preview_image_size(img)
        label = _placeholder_label(img, src)
        placeholder = soup.new_tag("div")
        placeholder["title"] = reason
        placeholder["style"] = (
            "display: inline-flex; align-items: center; justify-content:"
            f" center; width: {width}px; height: {height}px;"
            " background: #e3e3e3; border: 1px dashed #999; color: #555;"
            " font: 12px/1.4 sans-serif; text-align: center;"
            " box-sizing: border-box; padding: 8px; overflow: hidden;"
        )
        placeholder.string = label
        img.replace_with(placeholder)
    return str(soup)


def _unfold_header_value(raw: str) -> str:
    """Unfold a header value: a line break plus following whitespace
    is a fold (RFC 5322), so it becomes a single space.

    Gmail folds long X-Gmail-Labels values across lines; without
    this the CSV reader below treats an unquoted newline as the end
    of the record and silently drops every label after it.
    """
    normalised = raw.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n[ \t]*", " ", normalised)


def parse_gmail_labels(raw: str) -> list[str]:
    """Split an ``X-Gmail-Labels`` header value into label names.

    Gmail CSV-quotes a label that contains a comma or a double-quote
    (wrapping it in quotes and doubling inner quotes), so a naive
    split on "," breaks such a label into fragments and leaves the
    escape quotes in place — a sender-style label like
    ``"Rogers, Inc" <rogers@example.com>`` came out as three
    fragments starting with three double-quotes. Parse the header as
    one CSV record instead (``skipinitialspace``, because Gmail
    separates fields with ", "). A header the CSV reader rejects
    falls back to the plain split.
    """
    if not raw.strip():
        return []
    unfolded = _unfold_header_value(raw)
    try:
        labels = next(csv.reader(io.StringIO(unfolded), skipinitialspace=True))
    except csv.Error:
        labels = unfolded.split(",")
    return [label.strip() for label in labels if label.strip()]


def parse_message(msg: Message) -> ParsedMboxMessage:
    """Parse one ``email.message.Message`` into a ``ParsedMboxMessage``."""
    raw_headers = "\n".join(f"{k}: {v}" for k, v in msg.items())
    labels = parse_gmail_labels(decode_header_value(msg.get("X-Gmail-Labels", "")))
    date_header = msg.get("Date", "") or ""
    date = parse_date_header(date_header)
    # No fallback to "now": a missing or unparseable Date stays unknown
    # (see EmailData). Callers that need a filename use a "nodate" stem.

    sender = _format_addresses(msg.get("From"))
    subject = decode_header_value(msg.get("Subject", ""))
    headers: dict[str, Any] = {
        "subject": subject,
        "from": sender,
        "date": date_header,
        "to": _format_addresses(msg.get("To")),
        "cc": _format_addresses(msg.get("Cc")),
        "bcc": _format_addresses(msg.get("Bcc")),
        # Duplicate Received headers are joined with a space, the same
        # rule as headers_dict in process_email.py, so the timezone
        # scan sees every hop.
        "received": " ".join(msg.get_all("Received", [])),
        "list-id": msg.get("List-ID", "") or "",
        "precedence": msg.get("Precedence", "") or "",
        # Threading and authentication headers are evidence, not noise:
        # the generator emits them into frontmatter, so keep them here
        # rather than dropping them at parse time.
        "in-reply-to": msg.get("In-Reply-To", "") or "",
        "references": msg.get("References", "") or "",
        "reply-to": _format_addresses(msg.get("Reply-To")),
        "authentication-results": msg.get("Authentication-Results", "") or "",
        "labelids": labels,
    }

    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[AttachmentMeta] = []
    inline_images: dict[str, AttachmentMeta] = {}

    # Walk every leaf part. Containers (multipart/*) have no payload.
    leaves = list(msg.walk()) if msg.is_multipart() else [msg]
    for part in leaves:
        if part.is_multipart():
            continue
        content_type = (part.get_content_type() or "").lower()
        disposition = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        if filename:
            filename = decode_header_value(filename)
        content_id = (part.get("Content-ID") or "").strip().strip("<>").strip().lower()
        is_inline_image = bool(content_id) and content_type.startswith("image/")

        if is_inline_image or disposition == "attachment" or filename:
            # Bytes are decoded once and retained on the metadata, so
            # the importer can extract them when asked; by default it
            # records only this metadata and never writes the bytes.
            # An inline image is also recorded under its Content-ID
            # for the preview, whether or not it carries a filename.
            data = decode_payload(part)
            if is_inline_image:
                inline_images[content_id] = AttachmentMeta(
                    filename=filename,
                    content_type=content_type,
                    size_bytes=len(data),
                    data=data,
                    content_id=content_id,
                )
            if disposition == "attachment" or filename:
                attachments.append(
                    AttachmentMeta(
                        filename=filename,
                        content_type=content_type,
                        size_bytes=len(data),
                        data=data,
                        content_id=content_id or None,
                    )
                )
            continue

        if content_type == "text/plain":
            text_parts.append(
                decode_text(decode_payload(part), part.get_content_charset())
            )
        elif content_type == "text/html":
            html_parts.append(
                decode_text(decode_payload(part), part.get_content_charset())
            )
        # Anything else without a filename or a Content-ID is
        # intentionally ignored: it is not readable body text and is
        # not a user attachment.

    body_html = sanitize_html(html_parts[0]) if html_parts else ""
    if text_parts:
        body_plain = "\n\n".join(p for p in text_parts if p.strip())
    elif body_html:
        # HTML-only message: derive plain text from it.
        body_plain = html_to_text(body_html)
    else:
        body_plain = ""

    return ParsedMboxMessage(
        message_id=decode_header_value(msg.get("Message-ID", "")).strip() or None,
        subject=subject,
        sender=sender,
        sender_address=_first_address(msg.get("From")),
        date=date,
        date_header=date_header,
        body_plain=body_plain,
        body_html=body_html,
        headers=headers,
        raw_headers=raw_headers,
        attachments=attachments,
        inline_images=inline_images,
    )


def iter_mbox(path: str | Path, start_index: int = 0) -> Generator[Message, None, None]:
    """Yield messages from the mbox file at *path*, in file order.

    The caller owns closing the generator (``gen.close()``) when it
    stops early, e.g. on ``--limit``; closing releases the file.
    Streaming matters: a Takeout archive can be multi-gigabyte, so the
    file is never loaded wholesale.

    ``start_index`` skips the first messages without parsing them:
    mailbox keys are sequential ints in file order, so the generator
    only fetches messages from that key onward. Used by import
    resume: the boundary scan still runs (every import pays it), but
    the skipped messages are never fetched or parsed.
    """
    box = mailbox.mbox(path, create=False)
    try:
        # .keys() is required: iterating the box itself yields
        # messages, not keys. mbox keys are sequential ints in file
        # order at runtime (typeshed types them as str); int() is a
        # no-op on them and keeps the comparison typed.
        for key in box.keys():  # noqa: SIM118 - see above
            if int(key) < start_index:
                continue
            yield box.get_message(key)
    finally:
        box.close()
