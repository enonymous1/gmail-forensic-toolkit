"""Non-destructive annotations: tags on reports, in their own database.

Tags are the investigator's workspace, not the evidence, so they live
in a sidecar file (``exports/tags.db``) — never in ``index.db``. The
index is a derived cache that a rebuild deletes and recreates; if
tags lived there, the first rebuild would wipe every tag. A separate
file also means deleting the index loses nothing the investigator
added, and deleting the tags loses nothing the import produced.

The identity is the report path (relative to ``exports/``, the same
key the index uses), so a tag survives an index rebuild and follows
the report it was put on. Tags compare case-insensitively (``tag``
is ``COLLATE NOCASE``): tagging a report ``Relevant`` and later
``relevant`` is the same tag, and searching for either spelling finds
it. The spelling stored is the one first added. ``created_at`` is
recorded (UTC ISO) for the chain of custody — when a tag was applied
— but the CLI prints names and counts, not timestamps.

Schema version 1: ``annotations`` (``report_path``, ``tag``,
``created_at``) plus a ``meta`` table holding ``schema_version``,
mirroring the index, so a future schema change can be detected
instead of silently misread.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = "1"


def default_tags_db_path(exports_dir: Path | str) -> Path:
    """Where the tags database lives for an exports directory."""
    return Path(exports_dir) / "tags.db"


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    return connection


def _ensure_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS annotations (
            report_path TEXT NOT NULL,
            tag TEXT COLLATE NOCASE NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (report_path, tag)
        );
        """
    )
    connection.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (SCHEMA_VERSION,),
    )
    connection.commit()


def _clean_tag(tag: str) -> str:
    """A tag is one stripped, non-empty string."""
    cleaned = tag.strip()
    if not cleaned:
        raise ValueError("Tag must not be empty.")
    return cleaned


def add_tag(db_path: Path | str, report_path: str, tag: str) -> bool:
    """Tag a report. True when the tag was added, False when it was
    already there (tagging is idempotent)."""
    cleaned = _clean_tag(tag)
    db = Path(db_path)
    connection = _connect(db)
    try:
        _ensure_schema(connection)
        cursor = connection.execute(
            "INSERT OR IGNORE INTO annotations"
            " (report_path, tag, created_at) VALUES (?, ?, ?)",
            (
                report_path,
                cleaned,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        connection.commit()
        return cursor.rowcount == 1
    finally:
        connection.close()


def remove_tag(db_path: Path | str, report_path: str, tag: str) -> bool:
    """Remove a tag from a report. True when one was removed, False
    when the report did not carry that tag (also idempotent)."""
    cleaned = _clean_tag(tag)
    db = Path(db_path)
    connection = _connect(db)
    try:
        _ensure_schema(connection)
        cursor = connection.execute(
            "DELETE FROM annotations WHERE report_path = ? AND tag = ?",
            (report_path, cleaned),
        )
        connection.commit()
        return cursor.rowcount == 1
    finally:
        connection.close()


def tags_for_report(db_path: Path | str, report_path: str) -> list[str]:
    """The tags on one report, alphabetically."""
    db = Path(db_path)
    if not db.is_file():
        return []
    connection = _connect(db)
    try:
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT tag FROM annotations WHERE report_path = ?"
                " ORDER BY tag COLLATE NOCASE",
                (report_path,),
            )
        ]
    finally:
        connection.close()


def list_tags(db_path: Path | str) -> list[tuple[str, int]]:
    """Every tag with its report count, most-used first (ties
    alphabetically)."""
    db = Path(db_path)
    if not db.is_file():
        return []
    connection = _connect(db)
    try:
        return [
            (str(row[0]), int(row[1]))
            for row in connection.execute(
                "SELECT tag, COUNT(*) FROM annotations"
                " GROUP BY tag COLLATE NOCASE"
                " ORDER BY COUNT(*) DESC, tag COLLATE NOCASE"
            )
        ]
    finally:
        connection.close()


def reports_for_tag(db_path: Path | str, tag: str) -> list[str]:
    """The reports carrying a tag, by path."""
    cleaned = _clean_tag(tag)
    db = Path(db_path)
    if not db.is_file():
        return []
    connection = _connect(db)
    try:
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT report_path FROM annotations WHERE tag = ?"
                " ORDER BY report_path",
                (cleaned,),
            )
        ]
    finally:
        connection.close()
