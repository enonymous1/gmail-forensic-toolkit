"""Named-timezone date parsing: RFC 2822 zones dateutil forgets."""

from __future__ import annotations

import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from dateutil.parser import UnknownTimezoneWarning

from gmail_toolkit.cli import mbox as mbox_module
from gmail_toolkit.dates import parse_date_header, wallclock_to_epoch
from gmail_toolkit.forensics.headers import get_sender_timezone
from gmail_toolkit.mbox_parser import parse_message

_NAMED_OFFSETS = {
    "UT": 0,
    "UTC": 0,
    "GMT": 0,
    "Z": 0,
    "EST": -5,
    "EDT": -4,
    "CST": -6,
    "CDT": -5,
    "MST": -7,
    "MDT": -6,
    "PST": -8,
    "PDT": -7,
}


@pytest.mark.parametrize("zone,hours", sorted(_NAMED_OFFSETS.items()))
def test_named_zone_parses_aware_without_warning(zone: str, hours: int) -> None:
    with warnings.catch_warnings():
        # Any warning here is a failure: the zone must be understood.
        warnings.simplefilter("error")
        parsed = parse_date_header(f"Mon, 21 Jul 2026 10:00:00 {zone}")
    assert parsed is not None
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(hours=hours)
    assert parsed.replace(tzinfo=None) == datetime(2026, 7, 21, 10, 0)


def test_numeric_offset_unchanged() -> None:
    parsed = parse_date_header("Mon, 21 Jul 2026 10:00:00 -0400")
    assert parsed is not None
    assert parsed.utcoffset() == timedelta(hours=-4)


def test_missing_and_unparseable_still_none() -> None:
    assert parse_date_header(None) is None
    assert parse_date_header("") is None
    assert parse_date_header("not a date") is None


def test_unknown_zone_still_warns_and_returns_naive() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        parsed = parse_date_header("Mon, 21 Jul 2026 10:00:00 XYZ")
    assert parsed is not None
    assert parsed.tzinfo is None
    assert any(issubclass(w.category, UnknownTimezoneWarning) for w in caught), (
        "an unknown zone must still warn, not silently pass"
    )


def test_parse_message_pdt_date_is_aware() -> None:
    from email import message_from_string

    msg = message_from_string(
        "Message-ID: <pdt@example.com>\n"
        "From: Sender <sender@example.com>\n"
        "Date: Mon, 21 Jul 2026 10:00:00 PDT\n"
        "Subject: Named zone\n"
        'Content-Type: text/plain; charset="utf-8"\n'
        "\n"
        "Body.\n"
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        parsed = parse_message(msg)
    assert parsed.date is not None
    assert parsed.date.utcoffset() == timedelta(hours=-7)


def test_get_sender_timezone_reads_named_zone() -> None:
    assert get_sender_timezone({"date": "Mon, 21 Jul 2026 10:00:00 EDT"}) == "EDT"
    assert get_sender_timezone({"date": "Mon, 21 Jul 2026 10:00:00 -0400"}) == "-0400"


def test_preview_pdt_date_is_aware_without_warning(tmp_path: Path) -> None:
    mbox_file = tmp_path / "zones.mbox"
    mbox_file.write_text(
        "From sender@example.com Mon Jul 21 10:00:00 2026\n"
        "Message-ID: <pdt@example.com>\n"
        "From: Sender <sender@example.com>\n"
        "Date: Mon, 21 Jul 2026 10:00:00 PDT\n"
        "Subject: Named zone\n"
        'Content-Type: text/plain; charset="utf-8"\n'
        "\n"
        "Body.\n",
        encoding="utf-8",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        data = mbox_module.preview_mbox(mbox_file, tmp_path / "exports")
    assert data["with_date"] == 1
    assert data["without_date"] == 0
    assert data["date_min"] == datetime(2026, 7, 21, 17, 0, tzinfo=timezone.utc)
    assert data["date_max"] == datetime(2026, 7, 21, 17, 0, tzinfo=timezone.utc)


def _epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()
    )


def test_wallclock_to_epoch() -> None:
    assert wallclock_to_epoch("2026-07-21 10:00:00", "EDT") == _epoch(2026, 7, 21, 14)
    assert wallclock_to_epoch("2026-07-21 10:00:00", "-0400") == _epoch(2026, 7, 21, 14)
    assert wallclock_to_epoch("2026-07-21 10:00:00", "+0530") == _epoch(
        2026, 7, 21, 4, 30
    )
    assert wallclock_to_epoch("2026-07-21 10:00:00", "UTC") == _epoch(2026, 7, 21, 10)
    assert wallclock_to_epoch("Unknown", "EDT") is None
    assert wallclock_to_epoch("2026-07-21 10:00:00", "BST") is None
    assert wallclock_to_epoch("2026-07-21 10:00:00", "") is None
    assert wallclock_to_epoch("not a date", "EDT") is None
