"""Read-only local viewer for an ``exports/`` directory.

This module is deliberately isolated from the rest of the toolkit: it
never imports ``auth``, ``gmail_api`` or ``calendar_api``, so it cannot
call the Gmail/Calendar APIs, cannot see the OAuth token, and cannot
modify anything. It only reads files that already exist under the
exports directory and renders them as HTML.

The routes are GET-only by construction (there is no POST handler to
forget about), and the server binds to 127.0.0.1 only — see
``cli/serve.py``, which deliberately offers no ``--host`` flag. Serving
real mailbox content anywhere beyond this machine would break the
project's "nothing leaves the machine" story.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections import Counter
from email import message_from_bytes
from pathlib import Path
from typing import Any

import markdown
import yaml
from flask import Flask, Response, abort, render_template, request

from .mbox_parser import parse_message, prepare_preview_html
from .paths import default_derived_dir, first_existing, iter_report_paths

# Reports per page on /reports. The list used to render every report
# in one table, which is a ~100 MB page at 300k reports.
PAGE_SIZE = 100

# Sort columns on /deals (?sort=, ?dir=).
_DEALS_SORT_COLUMNS = (
    "date",
    "store",
    "title",
    "deal_price",
    "list_price",
    "savings",
    "score",
)

# Deal snapshot filenames: <slug>-deals-<YYYY-MM-DD-HHMMSS>.json.
_DEALS_SNAPSHOT_RE = re.compile(
    r"^(?P<stem>.+)-deals-(?P<stamp>\d{4}-\d{2}-\d{2}-\d{6})\.json$"
)

# Content-Security-Policy for the HTML preview: nothing loads from the
# network at all (no tracking pixel, no webfont, no external image),
# inline styles are allowed so the mail's own formatting renders, and
# embedded data: images are allowed because they are self-contained.
_PREVIEW_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"

# Columns the index-backed listing needs from the messages table.
_INDEX_COLUMNS = {"report_path", "brand", "sender", "subject", "date", "type", "scope"}

# Columns shown on the calendar page. Event CSVs come in two shapes
# (full events vs upcoming), so only columns present in a row are shown.
_EVENT_COLUMNS = (
    "Calendar",
    "Event Name",
    "Start Time",
    "End Time",
    "Description",
    "Location",
    "Status",
    "Creator Email",
    "Organizer Email",
    "Attendees",
)


def _preview_eml_path(root: Path, rel: str, frontmatter: dict[str, Any]) -> Path | None:
    """The saved ``.eml`` for a report, or None when there is not one.

    ``RawFile`` is the ``.eml`` filename beside the report (set by
    ``--save-eml`` at import). The resolved path must stay inside the
    exports directory, like every other path the viewer serves.
    """
    raw_file = frontmatter.get("RawFile")
    if not raw_file:
        return None
    return _resolve_within(root, str(Path(rel).parent / str(raw_file)))


def _no_preview_page(note: str) -> Response:
    """A plain page saying why there is no HTML preview (the report
    exists; only the preview is unavailable, so this is a 200)."""
    page = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>No preview</title></head><body><p>"
        f"{note}</p></body></html>"
    )
    response = Response(page, mimetype="text/html; charset=utf-8")
    response.headers["Content-Security-Policy"] = _PREVIEW_CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _resolve_within(root: Path, rel: str) -> Path | None:
    """Resolve *rel* under *root*, or return None if it escapes.

    ``..`` segments, absolute paths, and symlinks pointing outside the
    exports directory are all rejected: the resolved path must stay
    inside the resolved root.
    """
    resolved_root = root.resolve()
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    return candidate


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split a report into its YAML frontmatter dict and body text."""
    if not text.startswith("---\n"):
        return {}, text
    closing = text.find("\n---\n", 4)
    if closing == -1:
        return {}, text
    try:
        data = yaml.safe_load(text[4:closing]) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(data, dict):
        return {}, text
    return data, text[closing + 5 :]


def _escape_like(value: str) -> str:
    """Escape ``%``, ``_``, and ``\\`` for a SQL LIKE pattern."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _index_state(root: Path) -> tuple[sqlite3.Connection, bool] | None:
    """Open ``root/index.db`` read-only; ``(connection, has_date_utc)``.

    Returns None when there is no index, or when it is not usable
    (not a database, no messages table, missing columns). The viewer
    never creates or modifies the index — the connection is
    ``mode=ro`` — and any failure here falls back to the file scan,
    so a bad index can only make the viewer slow, never broken.
    """
    db = root / "index.db"
    if not db.is_file():
        return None
    try:
        connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
    except sqlite3.Error:
        connection.close()
        return None
    if not columns >= _INDEX_COLUMNS:
        connection.close()
        return None
    return connection, "date_utc" in columns


def _page_number(raw: str) -> int:
    """Parse a ``page`` query value; anything invalid is page 1."""
    try:
        page = int(raw)
    except ValueError:
        return 1
    return max(page, 1)


def _day_expression(has_epoch: bool) -> str:
    """SQL for the UTC day (``YYYY-MM-DD``) of a message, or ``'Undated'``.

    The epoch when the index has it, else the first ten characters of
    the wall-clock date string (``'Unknown'`` when there is no date).
    One expression serves both the dates aggregation and the date
    filter, so a day clicked on /dates and the same day filtered on
    /reports always mean the same set of reports. Columns are
    qualified with ``messages.``: the label facet joins
    ``json_each``, which also produces a ``type`` column.
    """
    if has_epoch:
        return "COALESCE(date(messages.date_utc, 'unixepoch'), 'Undated')"
    return "COALESCE(NULLIF(substr(messages.date, 1, 10), 'Unknown'), 'Undated')"


def _and_where(where: str, condition: str) -> str:
    """Append a condition to a WHERE clause (``''`` or ``' WHERE ...'``)."""
    return f"{where} AND {condition}" if where else f" WHERE {condition}"


def _index_where(
    brand: str = "",
    query: str = "",
    sender: str = "",
    date: str = "",
    label: str = "",
    *,
    has_epoch: bool = True,
    exclude: str = "",
) -> tuple[str, list[Any]]:
    """The WHERE clause (and params) the filters share.

    ``exclude`` names one dimension to leave out, so a facet's options
    are computed from the other active filters (cascading). The date
    filter is a UTC day (``YYYY-MM-DD``) from the epoch when the index
    has it, else the wall-clock date string; ``Undated`` matches
    reports with no parseable date. The label filter matches one exact
    label inside the JSON list column: the LIKE pattern carries the
    quotes, so ``"evil.com"`` matches and ``"not-evil.com"`` does not
    (mirrors ``index_db._json_value_condition``).
    """
    conditions: list[str] = []
    params: list[Any] = []
    if brand and exclude != "brand":
        conditions.append("messages.brand = ?")
        params.append(brand)
    if sender and exclude != "sender":
        conditions.append("messages.sender = ?")
        params.append(sender)
    if date and exclude != "date":
        conditions.append(f"{_day_expression(has_epoch)} = ?")
        params.append(date)
    if label and exclude != "label":
        conditions.append("messages.labels LIKE ? ESCAPE '\\'")
        params.append(f'%"{_escape_like(label)}"%')
    if query:
        conditions.append(
            "(LOWER(messages.sender) || ' ' || LOWER(messages.subject)"
            " || ' ' || LOWER(messages.brand)"
            " || ' ' || LOWER(messages.type)) LIKE ? ESCAPE '\\'"
        )
        params.append(f"%{_escape_like(query.lower())}%")
    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    return where, params


def _index_total(
    connection: sqlite3.Connection,
    *,
    brand: str = "",
    query: str = "",
    sender: str = "",
    date: str = "",
    label: str = "",
    has_epoch: bool = True,
) -> int:
    """How many reports the filters match, for pagination."""
    where, params = _index_where(brand, query, sender, date, label, has_epoch=has_epoch)
    return connection.execute(
        f"SELECT COUNT(*) FROM messages{where}", params
    ).fetchone()[0]


def _index_brand_counts(connection: sqlite3.Connection) -> list[tuple[str, int]]:
    """Every non-empty brand with its report count, for the sidebar."""
    return [
        (str(row[0]), int(row[1]))
        for row in connection.execute(
            "SELECT brand, COUNT(*) FROM messages"
            " WHERE brand != '' GROUP BY brand ORDER BY brand"
        )
    ]


def _index_sender_counts(connection: sqlite3.Connection) -> list[tuple[str, int]]:
    """Every non-empty sender with its report count, for the senders page.

    Most reports first, so the senders that matter are at the top.
    """
    return [
        (str(row[0]), int(row[1]))
        for row in connection.execute(
            "SELECT sender, COUNT(*) FROM messages"
            " WHERE sender != '' GROUP BY sender"
            " ORDER BY COUNT(*) DESC, sender"
        )
    ]


def _index_brand_counts_by_count(
    connection: sqlite3.Connection,
) -> list[tuple[str, int]]:
    """Every non-empty brand with its report count, for the brands page.

    Most reports first, so the brands that matter are at the top.
    """
    return [
        (str(row[0]), int(row[1]))
        for row in connection.execute(
            "SELECT brand, COUNT(*) FROM messages"
            " WHERE brand != '' GROUP BY brand"
            " ORDER BY COUNT(*) DESC, brand"
        )
    ]


def _read_home_summary(connection: sqlite3.Connection) -> dict[str, Any] | None:
    """The cached home page aggregates from ``meta``, or ``None``.

    ``None`` when the index predates the summary (built before this
    release and never updated since); the caller falls back to
    computing the counts live.
    """
    row = connection.execute(
        "SELECT value FROM meta WHERE key = 'home_summary'"
    ).fetchone()
    if row is None:
        return None
    try:
        summary = json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(summary, dict):
        return None
    try:
        return {
            "reports": int(summary["reports"]),
            "senders": int(summary["senders"]),
            "brands": int(summary["brands"]),
            "days": int(summary["days"]),
            "oldest": str(summary["oldest"]),
            "newest": str(summary["newest"]),
        }
    except (KeyError, TypeError, ValueError):
        return None


def _index_date_summary(
    connection: sqlite3.Connection, has_epoch: bool
) -> tuple[int, str, str]:
    """(day count, oldest day, newest day) for the home page.

    A single aggregate over the day expression, not the full per-day
    GROUP BY: the home page only shows how many days there are and
    the range, and building the whole (day, count) list just to count
    it and find its ends is the slowest query on the page. The day
    count includes 'Undated' (as the dates page does); the range is
    over dated days only, since 'Undated' sorts after every date.
    """
    day = _day_expression(has_epoch)
    row = connection.execute(
        f"SELECT COUNT(DISTINCT {day}),"
        f" MIN(CASE WHEN {day} != 'Undated' THEN {day} END),"
        f" MAX(CASE WHEN {day} != 'Undated' THEN {day} END) FROM messages"
    ).fetchone()
    return int(row[0]), str(row[1] or ""), str(row[2] or "")


def _index_date_counts(
    connection: sqlite3.Connection, has_epoch: bool
) -> list[tuple[str, int]]:
    """Every day with its report count, for the dates page.

    Newest day first, with undated reports last. The per-day
    aggregation is the data a timeline view would build on.
    """
    day = _day_expression(has_epoch)
    return [
        (str(row[0]), int(row[1]))
        for row in connection.execute(
            f"SELECT {day} AS report_day, COUNT(*) FROM messages"
            " GROUP BY report_day ORDER BY report_day = 'Undated',"
            " report_day DESC"
        )
    ]


def _scan_date_counts(
    reports: list[dict[str, Any]],
) -> list[tuple[str, int]]:
    """Per-day counts from file-scanned reports (no index).

    The wall-clock date string's date part, newest first, undated
    last — the same order the index path produces.
    """
    counts = Counter(
        r["date"][:10] if r["date"] != "Unknown" else "Undated" for r in reports
    )
    dated = sorted(
        (item for item in counts.items() if item[0] != "Undated"), reverse=True
    )
    return dated + [item for item in counts.items() if item[0] == "Undated"]


def _date_range_parts(
    rows: list[tuple[str, int]],
) -> tuple[str, str]:
    """(oldest, newest) dated day from per-day rows, ``''`` when none.

    The rows are newest-first with 'Undated' last; the range is over
    dated days only, so 'Undated' is skipped.
    """
    dated = [day for day, _ in rows if day != "Undated"]
    if not dated:
        return "", ""
    return dated[-1], dated[0]


def _date_range_from_parts(oldest: str, newest: str) -> str:
    """``'oldest to newest'``, a single day, or ``''`` when none."""
    if not oldest or not newest:
        return ""
    if oldest == newest:
        return oldest
    return f"{oldest} to {newest}"


def _index_facet_values(
    connection: sqlite3.Connection,
    has_epoch: bool,
    dimension: str,
    *,
    brand: str = "",
    query: str = "",
    sender: str = "",
    date: str = "",
    label: str = "",
) -> list[str]:
    """Distinct values of one dimension, given the other active filters.

    The dimension's own filter is excluded, so its dropdown lists what
    is still selectable (cascading). Dates are newest first with
    Undated last; the rest sort alphabetically.
    """
    where, params = _index_where(
        brand, query, sender, date, label, has_epoch=has_epoch, exclude=dimension
    )
    if dimension == "brand":
        where = _and_where(where, "brand != ''")
        sql = f"SELECT DISTINCT brand FROM messages{where} ORDER BY brand"
    elif dimension == "sender":
        where = _and_where(where, "sender != ''")
        sql = f"SELECT DISTINCT sender FROM messages{where} ORDER BY sender"
    elif dimension == "date":
        day = _day_expression(has_epoch)
        sql = (
            f"SELECT {day} AS report_day FROM messages{where}"
            " GROUP BY report_day ORDER BY report_day = 'Undated',"
            " report_day DESC"
        )
    elif dimension == "label":
        where = _and_where(where, "json_valid(messages.labels)")
        sql = (
            "SELECT value FROM messages, json_each(messages.labels)"
            f"{where} GROUP BY value ORDER BY value"
        )
    else:
        raise ValueError(f"unknown facet dimension: {dimension}")
    return [str(row[0]) for row in connection.execute(sql, params)]


_REPORT_SORT_COLUMNS = ("date", "brand", "sender", "subject", "type", "scope")


def _resolve_report_sort(sort: str) -> tuple[str, str]:
    """Validate a ``<column>_<asc|desc>`` sort; return (column, direction).

    Anything unrecognised falls back to date descending. A bare column
    with no direction sorts date descending, everything else ascending.
    """
    column, _, direction = sort.partition("_")
    if column not in _REPORT_SORT_COLUMNS:
        return "date", "desc"
    if direction not in ("asc", "desc"):
        return column, "desc" if column == "date" else "asc"
    return column, direction


def _report_order(column: str, direction: str, has_epoch: bool) -> str:
    """SQL ORDER BY fragment for the resolved sort.

    Built only from whitelisted column names and ASC/DESC literals,
    never from raw user input. The date column is the epoch when the
    index has it, else the wall-clock string; a non-date sort breaks
    ties newest-first, then by path, so pagination is stable.
    """
    date_col = "date_utc" if has_epoch else "date"
    order_col = date_col if column == "date" else column
    order = f"{order_col} {direction.upper()}"
    if column != "date":
        order += f", {date_col} DESC"
    return order + ", report_path"


def _sort_reports(
    reports: list[dict[str, Any]], column: str, direction: str
) -> list[dict[str, Any]]:
    """Sort file-scanned reports the way the index sorts them.

    The scan already arrives newest-first with dateless reports last,
    so date descending is a no-op. Date ascending reverses the dated
    reports and puts the dateless ones first (SQLite NULLs sort first
    ascending). Any other column sorts case-sensitively, and the
    stable sort keeps the newest-first order within equal values.
    """
    if column == "date" and direction == "desc":
        return reports
    if column == "date":
        known = [r for r in reports if r["date"] != "Unknown"]
        unknown = [r for r in reports if r["date"] == "Unknown"]
        return unknown + list(reversed(known))
    return sorted(
        reports, key=lambda r: str(r.get(column, "")), reverse=direction == "desc"
    )


def _index_page(
    connection: sqlite3.Connection,
    has_epoch: bool,
    *,
    brand: str = "",
    query: str = "",
    sender: str = "",
    date: str = "",
    label: str = "",
    page: int = 1,
    sort_column: str = "date",
    sort_direction: str = "desc",
) -> list[dict[str, Any]]:
    """One page of reports from the index.

    Ordering is by the message instant (``date_utc``) when the index
    has it, else by the wall-clock date string — the same order the
    file scan produces. The search box is the same substring the file
    scan does (one literal substring over sender, subject, brand, and
    type, joined with spaces), not the FTS query ``index search``
    runs. SQLite LIKE is ASCII case-insensitive, so a non-ASCII case
    difference can miss here where the file scan would match.
    """
    where, params = _index_where(brand, query, sender, date, label, has_epoch=has_epoch)
    order = _report_order(sort_column, sort_direction, has_epoch)
    offset = (page - 1) * PAGE_SIZE
    rows = connection.execute(
        "SELECT report_path, brand, sender, subject, date, type, scope"
        f" FROM messages{where} ORDER BY {order} LIMIT ? OFFSET ?",
        [*params, PAGE_SIZE, offset],
    ).fetchall()
    return [
        {
            "rel": report_path,
            "brand": brand,
            "sender": sender,
            "subject": subject,
            "date": date,
            "type": type,
            "scope": scope,
        }
        for report_path, brand, sender, subject, date, type, scope in rows
    ]


def _index_counts(connection: sqlite3.Connection) -> tuple[int, int, int]:
    """(report, sender, brand) counts for the home page, from the index."""
    row = connection.execute(
        "SELECT COUNT(*), COUNT(DISTINCT NULLIF(sender, '')),"
        " COUNT(DISTINCT NULLIF(brand, '')) FROM messages"
    ).fetchone()
    return row[0], row[1], row[2]


def _list_reports(root: Path) -> list[dict[str, Any]]:
    """Collect every ``*.md`` report under *root* with its frontmatter."""
    reports: list[dict[str, Any]] = []
    if not root.is_dir():
        return reports
    for path in iter_report_paths(root):
        frontmatter, _body = _parse_frontmatter(path.read_text(encoding="utf-8"))
        raw_labels = frontmatter.get("Labels", [])
        labels = (
            [str(item) for item in raw_labels]
            if isinstance(raw_labels, list)
            else [str(raw_labels)]
            if raw_labels
            else []
        )
        reports.append(
            {
                "rel": path.relative_to(root).as_posix(),
                "brand": str(frontmatter.get("Brand", "")),
                "sender": str(frontmatter.get("Sender", "")),
                "subject": str(frontmatter.get("Subject", "")),
                "date": str(frontmatter.get("Date", "Unknown")),
                "type": str(frontmatter.get("Type", "")),
                "scope": str(frontmatter.get("Scope", "")),
                "labels": labels,
            }
        )
    # Newest first; reports with no known date go last, never first.
    known = sorted(
        [r for r in reports if r["date"] != "Unknown"],
        key=lambda r: r["date"],
        reverse=True,
    )
    unknown = [r for r in reports if r["date"] == "Unknown"]
    return known + unknown


def _filter_reports(
    reports: list[dict[str, Any]],
    *,
    brand: str = "",
    query: str = "",
    sender: str = "",
    date: str = "",
    label: str = "",
    exclude: str = "",
) -> list[dict[str, Any]]:
    """Reports matching every active filter except the excluded dimension.

    The file-scan mirror of :func:`_index_where` with ``exclude``: a
    facet's options come from the other active filters (cascading).
    """
    out = reports
    if brand and exclude != "brand":
        out = [r for r in out if r["brand"] == brand]
    if sender and exclude != "sender":
        out = [r for r in out if r["sender"] == sender]
    if date and exclude != "date":
        if date == "Undated":
            out = [r for r in out if r["date"] == "Unknown"]
        else:
            out = [r for r in out if r["date"][:10] == date]
    if label and exclude != "label":
        out = [r for r in out if label in r["labels"]]
    if query:
        lowered = query.lower()
        out = [
            r
            for r in out
            if lowered
            in " ".join([r["sender"], r["subject"], r["brand"], r["type"]]).lower()
        ]
    return out


def _scan_facet_values(
    reports: list[dict[str, Any]],
    dimension: str,
    *,
    brand: str = "",
    query: str = "",
    sender: str = "",
    date: str = "",
    label: str = "",
) -> list[str]:
    """Distinct values of one dimension, given the other active filters.

    The file-scan mirror of :func:`_index_facet_values`. Dates are
    newest first with Undated last; the rest sort alphabetically.
    """
    subset = _filter_reports(
        reports,
        brand=brand,
        query=query,
        sender=sender,
        date=date,
        label=label,
        exclude=dimension,
    )
    if dimension == "brand":
        return sorted({r["brand"] for r in subset if r["brand"]})
    if dimension == "sender":
        return sorted({r["sender"] for r in subset if r["sender"]})
    if dimension == "date":
        days = {r["date"][:10] if r["date"] != "Unknown" else "Undated" for r in subset}
        dated = sorted((d for d in days if d != "Undated"), reverse=True)
        return dated + (["Undated"] if "Undated" in days else [])
    if dimension == "label":
        return sorted({lab for r in subset for lab in r["labels"] if lab})
    raise ValueError(f"unknown facet dimension: {dimension}")


def _read_labels(root: Path) -> tuple[list[dict[str, Any]], str | None]:
    """Read the label inventory; the second value is a warning.

    The derived root is checked first (``derived/labels/labels.json``,
    the sibling of the exports dir), then the old location inside the
    exports dir, so an account that has not migrated yet still works
    — the fallback is flagged on the page. A missing inventory is a
    normal empty state (no inventory exported yet). A malformed file
    is not: the warning is shown on the page rather than silently
    presenting an empty table as if it were true.
    """
    new_path = default_derived_dir(root) / "labels" / "labels.json"
    old_path = root / "labels" / "labels.json"
    path = first_existing(new_path, old_path)
    if path is None:
        return [], None
    warning = None
    if path == old_path:
        warning = (
            f"Label inventory read from {old_path} (old location); "
            "run `exports migrate` to move it to derived/labels/."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return [], f"Could not read {path}: {exc}"
    if not isinstance(data, list):
        return [], f"Unexpected label inventory shape in {path}: expected a list."
    rows = [row for row in data if isinstance(row, dict)]
    return rows, warning


def _read_filters(root: Path) -> tuple[list[dict[str, Any]], str | None]:
    """Read ``exports/filters/filters.json``; the second value is a warning.

    Same empty/malformed contract as :func:`_read_labels`: a missing
    file is a normal empty state, a malformed one is shown as a
    warning rather than an empty table.
    """
    path = root / "filters" / "filters.json"
    if not path.exists():
        return [], None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return [], f"Could not read {path}: {exc}"
    if not isinstance(data, list):
        return [], f"Unexpected filter list shape in {path}: expected a list."
    return [row for row in data if isinstance(row, dict)], None


def _resolve_filter_label_ids(
    filters: list[dict[str, Any]], labels: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Resolve a filter's add/remove label IDs to names, in place.

    The API returns opaque IDs (``Label_123``); the labels inventory
    maps them to the names the user recognises. An ID with no entry
    in the inventory keeps its raw value, so nothing is lost when
    the inventory is missing or stale.
    """
    names = {
        str(row.get("id", "")): str(row.get("name", ""))
        for row in labels
        if row.get("id") is not None
    }
    for entry in filters:
        action = entry.get("action")
        if not isinstance(action, dict):
            continue
        for key in ("addLabelIds", "removeLabelIds"):
            ids = action.get(key)
            if isinstance(ids, list):
                action[key] = [names.get(str(item), str(item)) for item in ids]
    return filters


def _read_calendar(root: Path) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Read ``calendars.csv`` and every ``events.csv`` under ``calendar/``."""
    calendars: list[dict[str, str]] = []
    calendars_path = root / "calendar" / "calendars.csv"
    if calendars_path.exists():
        with calendars_path.open(newline="", encoding="utf-8") as handle:
            calendars = list(csv.DictReader(handle))
    events: list[dict[str, str]] = []
    events_root = root / "calendar" / "events"
    if events_root.is_dir():
        for path in sorted(events_root.rglob("events.csv")):
            with path.open(newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    row = dict(row)
                    row["Calendar"] = path.parent.name
                    events.append(row)
    events.sort(key=lambda row: row.get("Start Time", ""), reverse=True)
    return calendars, events


def _parse_deal_price(raw: Any) -> float | None:
    """A deal price as a number, or None when it does not parse.

    Extracts store prices as plain text without ``$`` or thousands
    commas (``"19.20"``, ``"10"``); a ``$``, commas, or a ``from ``
    prefix are stripped too, so a hand-edited snapshot still sorts
    instead of crashing the page.
    """
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw or "").strip()
    for prefix in ("from ", "From ", "FROM "):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
    text = text.replace("$", "").replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _snapshot_display_stamp(stamp: str) -> str:
    """A snapshot filename stamp as a readable run time."""
    if len(stamp) == 17:  # YYYY-MM-DD-HHMMSS
        return f"{stamp[:10]} {stamp[11:13]}:{stamp[13:15]}:{stamp[15:17]}"
    return stamp


def _list_deal_snapshots(root: Path) -> tuple[list[dict[str, Any]], str | None]:
    """Deal snapshots, newest first; the second value is a warning.

    The derived root (``derived/deals/``) is checked first, then the
    old location inside the exports dir, so an account that has not
    migrated yet still works — the fallback is flagged on the page,
    like :func:`_read_labels`. A missing directory on both sides is
    a normal empty state. Each entry carries the file stem (the
    ``?snapshot=`` value), the run timestamp parsed from the
    filename, and the path. Only the JSON is ever listed: the CSV
    carries the same rows and the page never reads it.
    """
    new_dir = default_derived_dir(root) / "deals"
    old_dir = root / "deals"
    warning = None
    paths: list[Path] = []
    for directory in (new_dir, old_dir):
        if not directory.is_dir():
            continue
        paths = sorted(directory.glob("*-deals-*.json"))
        if paths:
            if directory == old_dir:
                warning = (
                    f"Deal snapshots read from {old_dir} (old location); "
                    "run `exports migrate` to move them to derived/deals/."
                )
            break
    snapshots = []
    for path in paths:
        match = _DEALS_SNAPSHOT_RE.match(path.name)
        stamp = match.group("stamp") if match else ""
        snapshots.append(
            {
                "stem": path.stem,
                "stamp": stamp,
                "display": _snapshot_display_stamp(stamp) if stamp else path.stem,
                "path": path,
            }
        )
    snapshots.sort(key=lambda item: (item["stamp"], item["stem"]), reverse=True)
    return snapshots, warning


def _read_deal_snapshot(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    """Rows of one deal snapshot; malformed data is a warning.

    Same empty/malformed contract as :func:`_read_labels`: a missing
    file is a normal empty state, a malformed one is shown as a
    warning rather than an empty table.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return [], f"Could not read {path}: {exc}"
    if not isinstance(data, list):
        return [], f"Unexpected deal snapshot shape in {path}: expected a list."
    return [row for row in data if isinstance(row, dict)], None


def _enrich_deal_row(row: dict[str, Any]) -> dict[str, Any]:
    """A snapshot row with parsed prices and savings attached.

    The stored values stay as-is under their DEAL_FIELDS names; the
    ``_deal``, ``_list`` and ``_savings`` keys hold floats, or None
    when the stored text does not parse. Savings is list − deal only
    when both parse; it is never invented from a missing price.
    """
    enriched = dict(row)
    deal = _parse_deal_price(row.get("deal_price"))
    list_price = _parse_deal_price(row.get("list_price"))
    enriched["_deal"] = deal
    enriched["_list"] = list_price
    enriched["_savings"] = (
        list_price - deal if deal is not None and list_price is not None else None
    )
    return enriched


def _resolve_deals_sort(sort: str, direction: str) -> tuple[str, str]:
    """Validate a ``?sort=`` + ``?dir=`` pair; return (column, direction).

    Anything unrecognised falls back to date descending. A bare
    column with no direction sorts date descending, everything else
    ascending — the same rule as :func:`_resolve_report_sort`.
    """
    column = sort if sort in _DEALS_SORT_COLUMNS else "date"
    if direction not in ("asc", "desc"):
        return column, "desc" if column == "date" else "asc"
    return column, direction


def _deals_sort_key(row: dict[str, Any], column: str) -> tuple[int, Any]:
    """Sort key for one column: (0, value) when sortable, (1, 0) when not.

    The 1-group (an unparseable price, a missing score, a blank date)
    always sorts last, in either direction — the caller sorts the
    0-group and appends the 1-group instead of reversing the whole
    list, so a descending sort cannot promote the unknowns to the top.
    """
    if column in ("deal_price", "list_price", "savings"):
        key = {"deal_price": "_deal", "list_price": "_list", "savings": "_savings"}[
            column
        ]
        value = row.get(key)
        return (0, value) if value is not None else (1, 0.0)
    if column == "score":
        try:
            return (0, int(str(row.get("score"))))
        except (TypeError, ValueError):
            return (1, 0)
    text = str(row.get("email_date" if column == "date" else column, "") or "")
    return (0, text.casefold()) if text else (1, "")


def _sort_deals(
    rows: list[dict[str, Any]], column: str, direction: str
) -> list[dict[str, Any]]:
    """Sort snapshot rows, with a stable newest-first tiebreak.

    Rows are pre-sorted by email date (newest first) then title, so
    equal sort values keep a deterministic order across pages.
    """
    ordered = sorted(rows, key=lambda row: str(row.get("title") or "").casefold())
    ordered = sorted(
        ordered, key=lambda row: str(row.get("email_date") or ""), reverse=True
    )
    keyed = [row for row in ordered if _deals_sort_key(row, column)[0] == 0]
    unkeyed = [row for row in ordered if _deals_sort_key(row, column)[0] == 1]
    keyed.sort(
        key=lambda row: _deals_sort_key(row, column)[1],
        reverse=direction == "desc",
    )
    return keyed + unkeyed


def create_app(exports_dir: Path | str = Path("exports")) -> Flask:
    """Build the viewer app for *exports_dir* (default ``./exports``)."""
    root = Path(exports_dir)
    app = Flask(__name__)

    @app.get("/")
    def index() -> str:
        labels, _warning = _read_labels(root)
        filters, _filter_warning = _read_filters(root)
        _calendars, events = _read_calendar(root)
        state = _index_state(root)
        if state is not None:
            connection, has_epoch = state
            try:
                summary = _read_home_summary(connection)
                if summary is not None:
                    report_count = summary["reports"]
                    sender_count = summary["senders"]
                    brand_count = summary["brands"]
                    day_count = summary["days"]
                    oldest_day = summary["oldest"]
                    newest_day = summary["newest"]
                else:
                    report_count, sender_count, brand_count = _index_counts(connection)
                    day_count, oldest_day, newest_day = _index_date_summary(
                        connection, has_epoch
                    )
            finally:
                connection.close()
        else:
            reports = _list_reports(root)
            report_count = len(reports)
            sender_count = len({r["sender"] for r in reports if r["sender"]})
            brand_count = len({r["brand"] for r in reports if r["brand"]})
            date_rows = _scan_date_counts(reports)
            day_count = len(date_rows)
            oldest_day, newest_day = _date_range_parts(date_rows)
        return render_template(
            "index.html",
            exports_dir=str(root),
            report_count=report_count,
            sender_count=sender_count,
            brand_count=brand_count,
            day_count=day_count,
            date_range=_date_range_from_parts(oldest_day, newest_day),
            label_count=len(labels),
            filter_count=len(filters),
            event_count=len(events),
        )

    @app.get("/reports")
    def reports() -> str:
        query = request.args.get("q", "").strip()
        brand = request.args.get("brand", "").strip()
        sender = request.args.get("sender", "").strip()
        date = request.args.get("date", "").strip()
        label = request.args.get("label", "").strip()
        page = _page_number(request.args.get("page", "1"))
        sort_column, sort_direction = _resolve_report_sort(
            request.args.get("sort", "date_desc")
        )
        state = _index_state(root)
        if state is not None:
            connection, has_epoch = state
            try:
                # Total first, so an out-of-range page clamps to the
                # last page instead of rendering empty.
                total = _index_total(
                    connection,
                    brand=brand,
                    query=query,
                    sender=sender,
                    date=date,
                    label=label,
                    has_epoch=has_epoch,
                )
                # Each dropdown lists what is still selectable given
                # the other active filters (cascading).
                facet_kwargs = {
                    "brand": brand,
                    "query": query,
                    "sender": sender,
                    "date": date,
                    "label": label,
                }
                brands = _index_facet_values(
                    connection, has_epoch, "brand", **facet_kwargs
                )
                senders = _index_facet_values(
                    connection, has_epoch, "sender", **facet_kwargs
                )
                dates = _index_facet_values(
                    connection, has_epoch, "date", **facet_kwargs
                )
                labels = _index_facet_values(
                    connection, has_epoch, "label", **facet_kwargs
                )
                brand_counts = _index_brand_counts(connection)
                grand_total = connection.execute(
                    "SELECT COUNT(*) FROM messages"
                ).fetchone()[0]
                total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
                page = min(page, total_pages)
                found = _index_page(
                    connection,
                    has_epoch,
                    brand=brand,
                    query=query,
                    sender=sender,
                    date=date,
                    label=label,
                    page=page,
                    sort_column=sort_column,
                    sort_direction=sort_direction,
                )
            finally:
                connection.close()
        else:
            all_reports = _list_reports(root)
            brand_counts = sorted(
                Counter(r["brand"] for r in all_reports if r["brand"]).items()
            )
            grand_total = len(all_reports)
            facet_kwargs = {
                "brand": brand,
                "query": query,
                "sender": sender,
                "date": date,
                "label": label,
            }
            brands = _scan_facet_values(all_reports, "brand", **facet_kwargs)
            senders = _scan_facet_values(all_reports, "sender", **facet_kwargs)
            dates = _scan_facet_values(all_reports, "date", **facet_kwargs)
            labels = _scan_facet_values(all_reports, "label", **facet_kwargs)
            found = _filter_reports(all_reports, **facet_kwargs)
            found = _sort_reports(found, sort_column, sort_direction)
            total = len(found)
            total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
            page = min(page, total_pages)
            found = found[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        return render_template(
            "reports.html",
            exports_dir=str(root),
            reports=found,
            brands=brands,
            senders=senders,
            dates=dates,
            labels=labels,
            brand_counts=brand_counts,
            grand_total=grand_total,
            query=query,
            brand=brand,
            sender=sender,
            date=date,
            label=label,
            page=page,
            total_pages=total_pages,
            total=total,
            sort_column=sort_column,
            sort_direction=sort_direction,
        )

    @app.get("/senders")
    def senders() -> str:
        """Every unique sender with its report count, most first."""
        state = _index_state(root)
        if state is not None:
            connection, _has_epoch = state
            try:
                rows = _index_sender_counts(connection)
            finally:
                connection.close()
        else:
            rows = sorted(
                Counter(
                    r["sender"] for r in _list_reports(root) if r["sender"]
                ).items(),
                key=lambda item: (-item[1], item[0]),
            )
        return render_template(
            "senders.html",
            exports_dir=str(root),
            senders=rows,
        )

    @app.get("/brands")
    def brands() -> str:
        """Every unique brand with its report count, most first."""
        state = _index_state(root)
        if state is not None:
            connection, _has_epoch = state
            try:
                rows = _index_brand_counts_by_count(connection)
            finally:
                connection.close()
        else:
            rows = sorted(
                Counter(r["brand"] for r in _list_reports(root) if r["brand"]).items(),
                key=lambda item: (-item[1], item[0]),
            )
        return render_template(
            "brands.html",
            exports_dir=str(root),
            brands=rows,
        )

    @app.get("/dates")
    def dates() -> str:
        """Every day with its report count, newest first (Undated last)."""
        state = _index_state(root)
        if state is not None:
            connection, has_epoch = state
            try:
                rows = _index_date_counts(connection, has_epoch)
            finally:
                connection.close()
        else:
            rows = _scan_date_counts(_list_reports(root))
        return render_template(
            "dates.html",
            exports_dir=str(root),
            dates=rows,
        )

    @app.get("/report/<path:rel>")
    def report(rel: str) -> str:
        path = _resolve_within(root, rel)
        if path is None or not path.is_file() or path.suffix != ".md":
            abort(404)
        frontmatter, body = _parse_frontmatter(path.read_text(encoding="utf-8"))
        html = markdown.markdown(body, extensions=["fenced_code", "tables"])
        eml_path = _preview_eml_path(root, rel, frontmatter)
        if eml_path is not None and eml_path.is_file():
            has_preview = True
            preview_note = ""
        elif frontmatter.get("RawFile"):
            has_preview = False
            preview_note = "The saved .eml for this report is missing."
        else:
            has_preview = False
            preview_note = (
                "No original HTML was saved for this report."
                " Re-import with --save-eml to enable the HTML preview."
            )
        # ?fragment=1 returns just the report (no nav, no note) for the
        # inspector pane on /reports; the full page is the default.
        template = (
            "report_fragment.html"
            if request.args.get("fragment") == "1"
            else "report.html"
        )
        return render_template(
            template,
            exports_dir=str(root),
            rel=rel,
            frontmatter=frontmatter,
            body_html=html,
            has_preview=has_preview,
            preview_note=preview_note,
        )

    @app.get("/preview/<path:rel>")
    def preview(rel: str) -> Response:
        """The original HTML of one report, sanitized and sealed.

        Parses the saved ``.eml`` on demand and takes the first HTML
        part exactly as the importer computed it (``parse_message`` +
        ``sanitize_html``), then resolves embedded ``cid:`` images to
        ``data:`` URIs and replaces anything that still cannot display
        with a greyed-out placeholder box, so the layout reads even
        though no external image loads. Served with a
        Content-Security-Policy that blocks every external load, so no
        tracking pixel fires. The report page opens this in a modal;
        opening it directly is the same sealed page. When there is no
        saved ``.eml``, or the message has no HTML part, a plain page
        says so instead of a 404: the report exists, only the preview
        is unavailable.
        """
        path = _resolve_within(root, rel)
        if path is None or not path.is_file() or path.suffix != ".md":
            abort(404)
        frontmatter, _body = _parse_frontmatter(path.read_text(encoding="utf-8"))
        eml_path = _preview_eml_path(root, rel, frontmatter)
        if eml_path is None:
            return _no_preview_page(
                "No original HTML was saved for this report."
                " Re-import with --save-eml to enable the HTML preview."
            )
        if not eml_path.is_file():
            return _no_preview_page("The saved .eml for this report is missing.")
        try:
            parsed = parse_message(message_from_bytes(eml_path.read_bytes()))
            html = prepare_preview_html(parsed.body_html, parsed.inline_images)
        except Exception:  # noqa: BLE001 - a malformed .eml is a preview miss
            return _no_preview_page("The saved .eml could not be parsed.")
        if not html:
            return _no_preview_page("This message has no HTML part (plain text only).")
        response = Response(html, mimetype="text/html; charset=utf-8")
        response.headers["Content-Security-Policy"] = _PREVIEW_CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/raw/<path:rel>")
    def raw(rel: str) -> Response:
        path = _resolve_within(root, rel)
        if path is None or not path.is_file() or path.suffix != ".md":
            abort(404)
        return Response(
            path.read_text(encoding="utf-8"), mimetype="text/plain; charset=utf-8"
        )

    @app.get("/labels")
    def labels() -> str:
        rows, warning = _read_labels(root)
        # A from-takeout inventory uses the name as the ID, so the ID
        # column would just repeat the Name column; show it only when
        # an inventory (e.g. from the live API) carries real IDs.
        # Unread counts are likewise blank for a from-takeout
        # inventory, so that column hides when every row is blank.
        show_id = any(
            row.get("id") is not None and row.get("id") != row.get("name")
            for row in rows
        )
        show_unread = any(row.get("messagesUnread") is not None for row in rows)
        return render_template(
            "labels.html",
            exports_dir=str(root),
            labels=rows,
            warning=warning,
            show_id=show_id,
            show_unread=show_unread,
        )

    @app.get("/filters")
    def filters() -> str:
        rows, warning = _read_filters(root)
        labels, _label_warning = _read_labels(root)
        return render_template(
            "filters.html",
            exports_dir=str(root),
            filters=_resolve_filter_label_ids(rows, labels),
            warning=warning,
        )

    @app.get("/deals")
    def deals() -> str:
        """Deal snapshots from `messages extract-deals`, newest run first."""
        snapshots, location_warning = _list_deal_snapshots(root)
        selected = request.args.get("snapshot", "").strip()
        snapshot = next((item for item in snapshots if item["stem"] == selected), None)
        if snapshot is None and snapshots:
            snapshot = snapshots[0]
        rows: list[dict[str, Any]] = []
        read_warning = None
        if snapshot is not None:
            rows, read_warning = _read_deal_snapshot(snapshot["path"])
        rows = [_enrich_deal_row(row) for row in rows]
        query = request.args.get("q", "").strip()
        store = request.args.get("store", "").strip()
        sort_column, sort_direction = _resolve_deals_sort(
            request.args.get("sort", "date"), request.args.get("dir", "")
        )
        page = _page_number(request.args.get("page", "1"))
        # The store dropdown lists the snapshot's stores, not the
        # filtered ones, so a store is never hidden by the search.
        stores = sorted(
            Counter(
                str(row.get("store") or "") for row in rows if row.get("store")
            ).items()
        )
        found = rows
        if query:
            needle = query.casefold()
            found = [
                row
                for row in found
                if needle in str(row.get("store") or "").casefold()
                or needle in str(row.get("title") or "").casefold()
            ]
        if store:
            found = [row for row in found if str(row.get("store") or "") == store]
        found = _sort_deals(found, sort_column, sort_direction)
        total = len(found)
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, total_pages)
        warnings = [warning for warning in (location_warning, read_warning) if warning]
        return render_template(
            "deals.html",
            exports_dir=str(root),
            snapshots=snapshots,
            snapshot=snapshot,
            snapshot_total=len(rows),
            rows=found[(page - 1) * PAGE_SIZE : page * PAGE_SIZE],
            stores=stores,
            query=query,
            store=store,
            sort_column=sort_column,
            sort_direction=sort_direction,
            page=page,
            total_pages=total_pages,
            total=total,
            read_warning=read_warning,
            warnings=warnings,
        )

    @app.get("/calendar")
    def calendar() -> str:
        calendars, events = _read_calendar(root)
        return render_template(
            "calendar.html",
            exports_dir=str(root),
            calendars=calendars,
            events=events,
            event_columns=_EVENT_COLUMNS,
        )

    return app
