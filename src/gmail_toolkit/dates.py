"""RFC 2822 date parsing with the named timezones dateutil forgets.

``dateutil.parser.parse`` does not understand the named zones RFC 2822
allows (UT, GMT, EST/EDT, CST/CDT, MST/MDT, PST/PDT): it warns
``UnknownTimezoneWarning`` and returns a naive datetime, which callers
then treat as UTC — a few hours wrong for every message carrying one.
A future dateutil version will raise instead of warning. Teach it the
standard names with ``tzinfos``, using the conventional offsets (the
same table ``email.utils`` uses).

Deliberately only the standard names: anything else (BST, CET, JST,
...) is genuinely ambiguous and still warns, as before.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import dateutil.parser

# Offsets in seconds from UTC.
NAMED_TIMEZONES: dict[str, int] = {
    "UT": 0,
    "UTC": 0,
    "GMT": 0,
    "Z": 0,
    "EST": -5 * 3600,
    "EDT": -4 * 3600,
    "CST": -6 * 3600,
    "CDT": -5 * 3600,
    "MST": -7 * 3600,
    "MDT": -6 * 3600,
    "PST": -8 * 3600,
    "PDT": -7 * 3600,
}


def parse_date_header(value: str | None) -> datetime | None:
    """Parse an RFC 2822 Date header; None when missing or unparseable.

    Named zones resolve to their conventional offsets instead of
    warning and coming back naive.
    """
    if not value:
        return None
    try:
        return dateutil.parser.parse(value, tzinfos=NAMED_TIMEZONES)
    except (ValueError, OverflowError, TypeError):
        return None


_NUMERIC_OFFSET = re.compile(r"^([+-])(\d{2})(\d{2})$")


def wallclock_to_epoch(date_str: str, tz_name: str) -> int | None:
    """Unix epoch for a frontmatter wall-clock date plus its timezone.

    The frontmatter ``Date`` is wall-clock (``YYYY-MM-DD HH:MM:SS``)
    and ``Timezone`` is what the sender's Date header carried: a zone
    name (``EDT``), a numeric offset (``-0400``), or ``UTC``. The epoch
    is wall-clock minus that offset. None when the date is ``Unknown``
    or unparsable, or the zone is unknown or ambiguous — and note the
    ``UTC`` fallback: when no zone was found the frontmatter says
    ``UTC``, so the epoch assumes UTC, the same approximation the
    Timezone field itself carries.
    """
    if not date_str or date_str == "Unknown":
        return None
    offset: int | None = NAMED_TIMEZONES.get(tz_name)
    if offset is None:
        match = _NUMERIC_OFFSET.match(tz_name or "")
        if match is None:
            return None
        sign = 1 if match.group(1) == "+" else -1
        offset = sign * (int(match.group(2)) * 3600 + int(match.group(3)) * 60)
    try:
        naive = datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    utc = naive - timedelta(seconds=offset)
    return int(utc.replace(tzinfo=timezone.utc).timestamp())
