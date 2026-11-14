"""Extract deal listings from archived Slickdeals digests.

Slickdeals is the heaviest sender on the account, and its digests
are the only reason the mail was kept: one digest carries a dozen
or more deals, each as a rigid block in the plain-text part — store,
title, deal price, list price, a score, "View Deal", and its link.
This module reads those blocks out of the already-archived .eml
files under the exports dir and writes them as one CSV and one JSON
under ``exports/deals/``. It is local only: no Gmail API calls, no
quota, no network.

Two honest limits, both in the docs as well as here. The links are
Slickdeals tracking redirects (``links.d.slickdeals.net``), kept
as-is — resolving them to the retailer would be one HTTP follow per
link, and there are thousands. And the prices are point-in-time: a
digest from last week is a price-history record, not a live deal.
Every row carries the source email's date and message id so it stays
attributable, and the same deal repeating across digests is one row
per occurrence — duplicates are the history, not an error.

The parser is keyed by sender address so another sender's digest
format can be added later; Slickdeals is the only one for now.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from pathlib import Path

from .index_db import _split_report
from .paths import (
    ensure_directory,
    iter_report_paths,
    sanitize_filename,
    write_text_atomic,
)

logger = logging.getLogger(__name__)

# Slickdeals mail arrives from both of these (seen live).
DEFAULT_SENDERS: tuple[str, ...] = (
    "deals@d.slickdeals.net",
    "deals@da.slickdeals.net",
)

DEAL_FIELDS: list[str] = [
    "email_date",
    "store",
    "title",
    "deal_price",
    "list_price",
    "score",
    "link",
    "message_id",
    "report_path",
]

# One deal block in a Slickdeals digest plain-text part:
#
#     <Store>
#     <Item title>
#
#     from $19.20        ("from" is sometimes absent: "$10")
#
#     $65.00
#
#     56
#
#     View Deal
#
#     https://links.d.slickdeals.net/z/...
#
# The link is optional: the last deal in a digest can carry no link
# (seen 2026-11-10 — the final block's "View Deal" is followed
# straight by the "See All" link), and dropping the block would lose
# the deal. Prices are the text as written, without "$" or thousands
# commas ("19.20", "10", "1299.99"), so a consumer can parse them
# as numbers without guessing at the currency formatting.
_PRICE = r"\$([\d,]+(?:\.\d{1,2})?)"
_DEAL_RE = re.compile(
    r"^([^\r\n]+)\r?\n"  # store
    r"([^\r\n]+)\r?\n"  # title
    r"\r?\n"
    r"(?:[Ff]rom )?" + _PRICE + r"\r?\n"  # deal price
    r"\r?\n" + _PRICE + r"\r?\n"  # list price
    r"\r?\n"
    r"(\d+)\r?\n"  # score
    r"\r?\n"
    r"View Deal\r?\n"
    r"(?:\r?\n(https?://\S+))?",  # deal link, optional
    re.M,
)


class UnreadableEmlError(ValueError):
    """An .eml file that cannot be read or parsed as a message."""


@dataclass(frozen=True)
class ParsedDeal:
    """One deal block, before it is attributed to its source email."""

    store: str
    title: str
    deal_price: str
    list_price: str
    score: int
    link: str


@dataclass(frozen=True)
class Deal(ParsedDeal):
    """One deal occurrence, attributed to the email it came from."""

    email_date: str = ""
    message_id: str = ""
    report_path: str = ""

    def as_dict(self) -> dict[str, str | int]:
        """Row for the CSV/JSON writers, in DEAL_FIELDS order."""
        return {name: getattr(self, name) for name in DEAL_FIELDS}


@dataclass
class ExtractStats:
    """What a scan saw, for the run summary."""

    reports: int = 0
    matched: int = 0
    no_eml: int = 0
    no_plain_part: int = 0
    unreadable: int = 0
    deals: int = 0
    deals_without_link: int = 0
    unparsed_blocks: int = 0


def parse_slickdeals_plain(text: str) -> tuple[list[ParsedDeal], int]:
    """Deals in a Slickdeals digest plain-text part, plus unparsed count.

    The second value counts "View Deal" occurrences no deal match
    covers: a digest that changed shape shows up here instead of
    silently losing deals. The header ("Today's Top Deal / Reveal
    the Deal!") and the footer sections carry no "View Deal", so
    they never count.
    """
    deals: list[ParsedDeal] = []
    spans: list[tuple[int, int]] = []
    for match in _DEAL_RE.finditer(text):
        store, title, price, was, score, link = match.groups()
        deals.append(
            ParsedDeal(
                store=store.strip(),
                title=title.strip(),
                deal_price=price.replace(",", ""),
                list_price=was.replace(",", ""),
                score=int(score),
                link=(link or "").strip(),
            )
        )
        spans.append(match.span())
    unparsed = 0
    start = 0
    while True:
        at = text.find("View Deal", start)
        if at == -1:
            break
        if not any(begin <= at < end for begin, end in spans):
            unparsed += 1
        start = at + len("View Deal")
    return deals, unparsed


# Parser per sender address (casefolded). Slickdeals only for now;
# another sender's digest gets its own parser here, and the scan
# below dispatches on it.
_PARSERS: dict[str, Callable[[str], tuple[list[ParsedDeal], int]]] = {
    address: parse_slickdeals_plain for address in DEFAULT_SENDERS
}


def parser_for_sender(
    address: str,
) -> Callable[[str], tuple[list[ParsedDeal], int]] | None:
    """The deal parser for *address*, or None when none is registered."""
    return _PARSERS.get(address.casefold())


def extract_plain_text(eml_path: Path) -> str | None:
    """The text/plain part of *eml_path*, or None when there is none.

    Raises UnreadableEmlError when the file cannot be read or parsed:
    the archive is hundreds of thousands of files, and one corrupt
    .eml must be counted and skipped, never crash the run — but it
    must not read as "no plain part" either, or a corrupt file would
    be indistinguishable from an HTML-only message.
    """
    try:
        data = eml_path.read_bytes()
        message = BytesParser(policy=policy.default).parsebytes(data)
        plain = message.get_body(preferencelist=("plain",))
        if plain is None:
            return None
        content = plain.get_content()
    except Exception as exc:  # noqa: BLE001 - corrupt input must not abort the run
        raise UnreadableEmlError(str(eml_path)) from exc
    return content if isinstance(content, str) else None


def _sender_address(sender_field: str) -> str:
    """The bare address from a frontmatter Sender value, casefolded."""
    return parseaddr(sender_field)[1].casefold()


def _eml_path(report_path: Path, frontmatter: dict) -> Path | None:
    """The .eml beside *report_path*: RawFile when present, else the stem."""
    raw_file = frontmatter.get("RawFile")
    if isinstance(raw_file, str) and raw_file:
        return report_path.parent / raw_file
    return report_path.with_suffix(".eml")


def extract_deals_from_exports(
    exports_dir: Path, sender_addresses: Iterable[str]
) -> tuple[list[Deal], ExtractStats]:
    """Extract deals from the sender's archived reports under *exports_dir*.

    Walks every report, keeps the ones whose frontmatter Sender is
    one of *sender_addresses*, and parses each one's saved .eml
    plain-text part with that sender's parser. A report with no
    saved .eml, an .eml with no plain part, and an unreadable .eml
    are counted separately and skipped — none of them aborts the
    scan. The same deal repeating across digests is one row per
    occurrence, with the source email's date and message id on each.
    """
    wanted = {address.casefold() for address in sender_addresses}
    parsers = {address: parser_for_sender(address) for address in wanted}
    deals: list[Deal] = []
    stats = ExtractStats()
    for report_path in iter_report_paths(exports_dir):
        stats.reports += 1
        if stats.reports % 5000 == 0:
            logger.info("Scanned %d report(s)...", stats.reports)
        try:
            text = report_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            logger.warning("Skipped unreadable report: %s", report_path)
            continue
        frontmatter, _, _ = _split_report(text)
        address = _sender_address(str(frontmatter.get("Sender") or ""))
        if address not in wanted:
            continue
        stats.matched += 1
        eml_path = _eml_path(report_path, frontmatter)
        if eml_path is None or not eml_path.is_file():
            stats.no_eml += 1
            continue
        try:
            plain = extract_plain_text(eml_path)
        except UnreadableEmlError:
            stats.unreadable += 1
            logger.warning("Skipped unreadable .eml: %s", eml_path)
            continue
        if plain is None:
            stats.no_plain_part += 1
            continue
        parser = parsers[address]
        # The CLI refuses a sender with no parser before the scan,
        # so this is unreachable in normal use — but a direct caller
        # could pass one, and silently using the wrong parser would
        # be worse than failing.
        if parser is None:  # pragma: no cover - guarded by the CLI
            raise ValueError(f"No deal parser for sender: {address!r}")
        found, unparsed = parser(plain)
        stats.unparsed_blocks += unparsed
        if unparsed:
            logger.warning(
                "%s: %d unparsed 'View Deal' block(s)",
                report_path.name,
                unparsed,
            )
        email_date = str(frontmatter.get("Date") or "")
        message_id = str(frontmatter.get("MessageID") or "")
        report_rel = report_path.relative_to(exports_dir).as_posix()
        for parsed in found:
            stats.deals += 1
            if not parsed.link:
                stats.deals_without_link += 1
            deals.append(
                Deal(
                    **parsed.__dict__,
                    email_date=email_date,
                    message_id=message_id,
                    report_path=report_rel,
                )
            )
    return deals, stats


def deals_output_paths(
    derived_dir: Path,
    sender_addresses: Iterable[str],
    stamp: str | None = None,
) -> tuple[Path, Path]:
    """Timestamped CSV + JSON paths under ``<derived>/deals/``.

    The stem names the sender ("slickdeals" for the default pair,
    the sanitized address otherwise) and the run timestamp, so one
    run never overwrites another: the output is a history record,
    and each run's file is its own snapshot.
    """
    stamp = stamp or datetime.now().strftime("%Y-%m-%d-%H%M%S")
    senders = [address.casefold() for address in sender_addresses]
    if set(senders) == set(DEFAULT_SENDERS):
        slug = "slickdeals"
    elif senders:
        slug = sanitize_filename(senders[0].replace("@", "_at_").replace(".", "_"))
    else:
        slug = "deals"
    base = ensure_directory(derived_dir / "deals") / f"{slug}-deals-{stamp}"
    return base.with_suffix(".csv"), base.with_suffix(".json")


def write_deals_csv(deals: list[Deal], path: Path) -> Path:
    """Write *deals* as CSV to *path*; return the path written."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=DEAL_FIELDS)
    writer.writeheader()
    writer.writerows([deal.as_dict() for deal in deals])
    write_text_atomic(path, buffer.getvalue())
    return path


def write_deals_json(deals: list[Deal], path: Path) -> Path:
    """Write *deals* as JSON to *path*; return the path written."""
    write_text_atomic(path, json.dumps([deal.as_dict() for deal in deals], indent=2))
    return path


def extract_summary(stats: ExtractStats) -> list[str]:
    """The run summary as printable lines."""
    return [
        f"  {stats.reports:,} report(s) scanned, {stats.matched:,} from the sender(s)",
        f"  {stats.no_eml:,} without a saved .eml, "
        f"{stats.no_plain_part:,} with no plain-text part, "
        f"{stats.unreadable:,} unreadable",
        f"  {stats.deals:,} deal(s) extracted "
        f"({stats.deals_without_link:,} without a link), "
        f"{stats.unparsed_blocks:,} unparsed 'View Deal' block(s)",
    ]


__all__ = [
    "DEAL_FIELDS",
    "DEFAULT_SENDERS",
    "Deal",
    "ExtractStats",
    "ParsedDeal",
    "UnreadableEmlError",
    "deals_output_paths",
    "extract_deals_from_exports",
    "extract_plain_text",
    "extract_summary",
    "parse_slickdeals_plain",
    "parser_for_sender",
    "write_deals_csv",
    "write_deals_json",
]
