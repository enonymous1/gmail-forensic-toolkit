"""Extract Coupons.com cashback rows from saved .eml files into a CSV.

Run from the project root, in the project venv::

    python scripts/extract_cashback.py [--dir DIR] [--output CSV]

``--dir`` is the sender directory holding the saved ``.eml`` files
(prompted for when omitted); ``--output`` is the CSV path (default
``cashback.csv`` in the current directory). Local only: no Gmail API
calls, no auth, no quota.

Two message shapes, both read from the plain-text part of the saved
``.eml`` (same approach as ``deals_extract`` — the ``.md`` reports
are never parsed):

- Receipt confirmation (``Great job, we got your receipt!``):
  ``You've successfully submitted your receipt for <store> on
  <MM/DD/YYYY> for the following:`` followed by one line per item,
  ``<product> $<amount> saved``. One CSV row per item.
- Payment notification (``You got paid! See your cash back``):
  ``Your cash back in the amount of $<amount> for your shopping trip
  to <store> on <MM/DD/YYYY> is in your PayPal account.`` One row per
  payment. The store slot is EMPTY in the messages seen so far
  ("trip to on <date>") — a payment records a blank store, never a
  guessed one; if a store is present it is recorded as written.

Amounts are the plain number without ``$`` or commas (``1.0``,
``2.0``) so Sheets sums the column. A message matching neither
shape is counted as skipped/unparsed and its subject printed — never
silently dropped. One row per occurrence: the same deal repeating
across messages is history, not an error.
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path

from gmail_toolkit.deals_extract import UnreadableEmlError
from gmail_toolkit.paths import write_text_atomic

CASHBACK_FIELDS: list[str] = [
    "email_date",
    "type",
    "store",
    "trip_date",
    "product",
    "amount",
    "message_id",
    "report_path",
]

# The apostrophe in "You've": straight in some messages, typographic
# in others. Built from chr() so the source carries no backslash
# escapes (they have been mangled in transit on this box before).
_APOS = "'" + chr(0x2019)

# A receipt header: "You've successfully submitted your receipt for
# Target on 03/09/2023 for the following:" — the store is not
# hardcoded; any store (or none) is taken as written.
_RECEIPT_RE = re.compile(
    "You[" + _APOS + "]ve successfully submitted your receipt for "
    "(.+?) on ([0-9][0-9]/[0-9][0-9]/[0-9][0-9][0-9][0-9]) "
    "for the following:"
)

# One receipt item: "Pillsbury (TM) $1.0 saved". The amount tolerates
# one or two decimals and thousands commas (stripped on capture).
_ITEM_RE = re.compile("([^$]+?) +[$]([0-9,]+(?:[.][0-9]{1,2})?) +saved")

# A payment: "Your cash back in the amount of $2.0 for your shopping
# trip to on 03/08/2023 is in your PayPal account." The store group
# is allowed to be empty — that is the shape seen so far, not an
# error — and is recorded blank when it is. The space before "on"
# is optional in the pattern: with an empty store the text reads
# "to on", so a required space there would never match.
_PAYMENT_RE = re.compile(
    "Your cash back in the amount of "
    "[$]([0-9,]+(?:[.][0-9]{1,2})?) for your shopping trip to "
    "(.*?) ?on ([0-9][0-9]/[0-9][0-9]/[0-9][0-9][0-9][0-9]) "
    "is in your PayPal account[.]"
)


@dataclass(frozen=True)
class CashbackRow:
    """One receipt item or one payment, before attribution."""

    type: str = ""  # "receipt" | "payment"
    store: str = ""
    trip_date: str = ""  # ISO YYYY-MM-DD
    product: str = ""  # receipt items only; blank for payments
    amount: str = ""  # plain number, no "$" or commas
    email_date: str = ""  # ISO YYYY-MM-DD, from the Date header
    message_id: str = ""
    report_path: str = ""

    def as_dict(self) -> dict[str, str]:
        """Row for the CSV writer, in CASHBACK_FIELDS order."""
        return {name: getattr(self, name) for name in CASHBACK_FIELDS}


@dataclass
class ExtractStats:
    """What a scan saw, for the run summary."""

    eml_files: int = 0
    receipt_rows: int = 0
    payment_rows: int = 0
    skipped: list[str] = field(default_factory=list)


def _iso_date(us_date: str) -> str | None:
    """MM/DD/YYYY to ISO YYYY-MM-DD, or None when it is not a date."""
    try:
        return datetime.strptime(us_date, "%m/%d/%Y").date().isoformat()
    except ValueError:
        return None


def _collapse(text: str) -> str:
    """Collapse every whitespace run to one space, for matching.

    The plain-text part wraps the sentences across lines; collapsing
    keeps the match working whatever the wrap is.
    """
    return " ".join(text.split())


def parse_cashback_plain(text: str) -> tuple[list[CashbackRow], bool]:
    """Rows in a cashback plain-text part, plus whether it matched.

    The second value says whether the text matched either known
    shape. A receipt with no items matches with zero rows; a message
    matching neither shape matches with zero rows and False, so the
    caller counts it as skipped/unparsed.
    """
    flat = _collapse(text)
    receipt = _RECEIPT_RE.search(flat)
    if receipt is not None:
        trip_iso = _iso_date(receipt.group(2))
        if trip_iso is None:
            return [], False
        store = receipt.group(1).strip()
        segment = flat[receipt.end() :]
        cut = segment.find("more cash to be had")
        if cut != -1:
            segment = segment[:cut]
        rows = [
            CashbackRow(
                type="receipt",
                store=store,
                trip_date=trip_iso,
                product=item.group(1).strip(),
                amount=item.group(2).replace(",", ""),
            )
            for item in _ITEM_RE.finditer(segment)
        ]
        return rows, True
    payment = _PAYMENT_RE.search(flat)
    if payment is not None:
        trip_iso = _iso_date(payment.group(3))
        if trip_iso is None:
            return [], False
        return [
            CashbackRow(
                type="payment",
                store=payment.group(2).strip(),
                trip_date=trip_iso,
                amount=payment.group(1).replace(",", ""),
            )
        ], True
    return [], False


@dataclass(frozen=True)
class EmlMessage:
    """What the scan needs from one saved .eml file."""

    email_date: str  # ISO YYYY-MM-DD, "" when the Date header is missing
    subject: str
    message_id: str
    plain: str | None  # None when there is no plain-text part


def _email_iso_date(raw: str) -> str:
    """An RFC date header to ISO YYYY-MM-DD, or "" when unusable."""
    if not raw:
        return ""
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return ""
    if parsed is None:
        return ""
    return parsed.date().isoformat()


def read_eml_from_bytes(data: bytes) -> EmlMessage:
    """Headers + plain-text part of one .eml's bytes.

    Raises UnreadableEmlError when the bytes cannot be parsed: the
    same distinction ``deals_extract`` makes, so a corrupt file is
    counted, never mistaken for an HTML-only message.
    """
    try:
        message = BytesParser(policy=policy.default).parsebytes(data)
        plain_part = message.get_body(preferencelist=("plain",))
        plain = None
        if plain_part is not None:
            content = plain_part.get_content()
            plain = content if isinstance(content, str) else None
        subject = str(message.get("Subject") or "").strip()
        message_id = str(message.get("Message-ID") or "").strip()
        email_date = _email_iso_date(str(message.get("Date") or ""))
    except Exception as exc:  # noqa: BLE001 - corrupt input must not abort the run
        raise UnreadableEmlError("unreadable .eml bytes") from exc
    return EmlMessage(
        email_date=email_date,
        subject=subject,
        message_id=message_id,
        plain=plain,
    )


def read_eml(eml_path: Path) -> EmlMessage:
    """Headers + plain-text part of *eml_path*."""
    try:
        data = eml_path.read_bytes()
    except OSError as exc:
        raise UnreadableEmlError(str(eml_path)) from exc
    try:
        return read_eml_from_bytes(data)
    except UnreadableEmlError as exc:
        raise UnreadableEmlError(str(eml_path)) from exc


def extract_cashback(eml_dir: Path) -> tuple[list[CashbackRow], ExtractStats]:
    """Extract cashback rows from every .eml in *eml_dir*, sorted order.

    Only ``*.eml`` files are read, one row per receipt item and one
    row per payment, no silent dedupe. A file that cannot be read, a
    file with no plain-text part, and a file matching neither shape
    are counted as skipped — with the subject where one exists — and
    none of them aborts the scan.
    """
    rows: list[CashbackRow] = []
    stats = ExtractStats()
    for eml_path in sorted(eml_dir.glob("*.eml")):
        stats.eml_files += 1
        try:
            message = read_eml(eml_path)
        except UnreadableEmlError:
            stats.skipped.append(f"{eml_path.name} (unreadable .eml)")
            continue
        if message.plain is None:
            stats.skipped.append(message.subject or eml_path.name)
            continue
        parsed, matched = parse_cashback_plain(message.plain)
        if not matched:
            stats.skipped.append(message.subject or eml_path.name)
            continue
        report_path = eml_path.with_suffix(".md")
        report = str(report_path if report_path.is_file() else eml_path)
        for row in parsed:
            attributed = replace(
                row,
                email_date=message.email_date,
                message_id=message.message_id,
                report_path=report,
            )
            rows.append(attributed)
            if attributed.type == "receipt":
                stats.receipt_rows += 1
            else:
                stats.payment_rows += 1
    return rows, stats


def write_cashback_csv(rows: list[CashbackRow], path: Path) -> Path:
    """Write *rows* as CSV to *path*; return the path written."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CASHBACK_FIELDS)
    writer.writeheader()
    writer.writerows([row.as_dict() for row in rows])
    write_text_atomic(path, buffer.getvalue())
    return path


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the script's command line."""
    parser = argparse.ArgumentParser(
        description=(
            "Extract Coupons.com cashback rows from saved .eml files "
            "into a Sheets-importable CSV."
        )
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="directory holding the .eml files; prompted for when omitted",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("cashback.csv"),
        help="CSV path to write (default: cashback.csv)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the extraction; return a process exit code."""
    args = parse_args(argv)
    eml_dir = args.dir
    if eml_dir is None:
        try:
            raw = input("Directory holding the .eml files: ").strip()
        except EOFError:
            raw = ""
        eml_dir = Path(raw) if raw else None
    if eml_dir is None or str(eml_dir) == "":
        print("Error: a directory is required", file=sys.stderr)
        return 2
    if not eml_dir.is_dir():
        print(f"Error: no such directory: {eml_dir}", file=sys.stderr)
        return 2
    rows, stats = extract_cashback(eml_dir)
    write_cashback_csv(rows, args.output)
    print(f"{stats.eml_files} .eml file(s) read")
    print(
        f"{len(rows)} row(s) written "
        f"({stats.receipt_rows} receipt, {stats.payment_rows} payment)"
    )
    if stats.skipped:
        print(f"{len(stats.skipped)} message(s) skipped/unparsed:")
        for item in stats.skipped:
            print(f"  - {item}")
    else:
        print("0 message(s) skipped/unparsed")
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
