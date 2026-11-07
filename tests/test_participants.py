"""Participants table + date_utc (schema v6): population, the
``--participant`` filter, and the cross-timezone ordering the epoch
column exists for."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from typer.testing import CliRunner

from gmail_toolkit import index_db
from gmail_toolkit.cli import mbox as mbox_module
from gmail_toolkit.cli.main import app
from gmail_toolkit.process_email import read_report_frontmatter
from tests.test_indicators import _IND_MBOX

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()
    )


def _import_indicators(tmp_path: Path) -> Path:
    exports = tmp_path / "exports"
    mbox_path = tmp_path / "ind.mbox"
    mbox_path.write_text(_IND_MBOX, encoding="utf-8")
    counts = mbox_module.import_mbox(mbox_path, exports)
    assert counts["imported"] == 2
    return exports


def _subjects(exports: Path, rows: list[dict]) -> list[str]:
    return [
        str(read_report_frontmatter(exports / r["report_path"])["Subject"])
        for r in rows
    ]


def test_participants_populated(tmp_path: Path) -> None:
    exports = _import_indicators(tmp_path)
    index_db.build_index(exports)
    connection = sqlite3.connect(exports / "index.db")
    rows = connection.execute(
        "SELECT report_path, address, role FROM participants ORDER BY address, role"
    ).fetchall()
    connection.close()
    by_report = {}
    for report_path, address, role in rows:
        subject = str(read_report_frontmatter(exports / report_path)["Subject"])
        by_report.setdefault(subject, set()).add((address, role))
    assert by_report == {
        "Indicator one": {
            ("sender@example.com", "from"),
            ("recipient@example.com", "to"),
        },
        "Indicator two": {
            ("other@example.com", "from"),
            ("recipient@example.com", "to"),
        },
    }


def test_index_search_by_participant(tmp_path: Path) -> None:
    exports = _import_indicators(tmp_path)
    index_db.build_index(exports)
    db = exports / "index.db"
    assert _subjects(
        exports, index_db.search_index(db, "", participant="sender@example.com")
    ) == ["Indicator one"]
    # The recipient is on both messages; the later instant comes first.
    assert _subjects(
        exports,
        index_db.search_index(db, "", participant="recipient@example.com"),
    ) == ["Indicator two", "Indicator one"]
    assert _subjects(
        exports, index_db.search_index(db, "", participant="other@example.com")
    ) == ["Indicator two"]
    # Addresses are lowercased at index time: either case matches.
    assert _subjects(
        exports, index_db.search_index(db, "", participant="SENDER@EXAMPLE.COM")
    ) == ["Indicator one"]
    assert index_db.search_index(db, "", participant="nobody@example.com") == []


def test_date_utc_populated(tmp_path: Path) -> None:
    exports = _import_indicators(tmp_path)
    index_db.build_index(exports)
    connection = sqlite3.connect(exports / "index.db")
    row = connection.execute(
        "SELECT date, timezone, date_utc FROM messages WHERE subject = 'Indicator one'"
    ).fetchone()
    connection.close()
    assert row[0] == "2026-07-21 10:00:00"
    assert row[1] == "-0400"
    assert row[2] == _epoch(2026, 7, 21, 14)


def test_utc_ordering_beats_wall_clock(tmp_path: Path) -> None:
    # A: wall clock 10:00 EDT (14:00 UTC). B: wall clock 09:00 PST
    # (17:00 UTC). By wall clock A is later; by instant B is later.
    # The filter-only search must order by instant.
    exports = tmp_path / "exports"
    for sender, subject, date, zone in (
        ("a@example.com", "Wall clock later", "2026-07-21 10:00:00", "EDT"),
        ("b@example.com", "Instant later", "2026-07-21 09:00:00", "PST"),
    ):
        sender_dir = exports / "Example" / sender.replace("@", "_at_")
        sender_dir.mkdir(parents=True)
        (sender_dir / f"2026-07-21_1000_{subject.replace(' ', '_')}.md").write_text(
            "---\n"
            "Brand: Example\n"
            f"Sender: {sender}\n"
            f"Subject: {subject}\n"
            f"Date: {date}\n"
            f"Timezone: {zone}\n"
            "To: Alice <alice@example.com>\n"
            "---\n\nBody\n",
            encoding="utf-8",
        )
    index_db.build_index(exports)
    rows = index_db.search_index(
        exports / "index.db", "", participant="alice@example.com"
    )
    assert [r["subject"] for r in rows] == ["Instant later", "Wall clock later"]


def test_update_rebuilds_v5_database(tmp_path: Path) -> None:
    exports_dir = tmp_path / "exports"
    sender_dir = exports_dir / "Example" / "sender_at_example_com"
    sender_dir.mkdir(parents=True)
    (sender_dir / "2026-07-21_1000_Test.md").write_text(
        "---\n"
        "Brand: Example\n"
        "Sender: Fictional Sender <sender@example.com>\n"
        "Subject: Participant test\n"
        "MessageID: v5-part\n"
        "Date: 2026-07-21 10:00:00\n"
        "Timezone: EDT\n"
        "To: Alice <alice@example.com>, Bob <bob@example.com>\n"
        "Cc: Carol <carol@example.com>\n"
        "---\n\nBody\n",
        encoding="utf-8",
    )
    db = exports_dir / "index.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO meta VALUES ('schema_version', '5')")
    connection.execute(
        "CREATE TABLE messages ("
        "report_path TEXT PRIMARY KEY, message_id TEXT, brand TEXT, "
        "sender TEXT, subject TEXT, date TEXT, type TEXT, scope TEXT, "
        "timezone TEXT, tracking_pixels INTEGER, tracking_links INTEGER, "
        "recipients_to TEXT, recipients_cc TEXT, labels TEXT, "
        "attachment_count INTEGER, attachment_names TEXT, "
        "attachment_paths TEXT, eml_path TEXT, eml_sha256 TEXT, "
        "eml_bytes INTEGER, source_file TEXT, in_reply_to TEXT, "
        "references_header TEXT, reply_to TEXT, auth_results TEXT, "
        "urls TEXT, domains TEXT, ips TEXT, attachment_sha256 TEXT, "
        "mtime REAL, size INTEGER)"
    )
    connection.commit()
    connection.close()
    counts = index_db.update_index(exports_dir)
    assert counts["messages"] == 1
    connection = sqlite3.connect(db)
    version = connection.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert version == "6"
    columns = [row[1] for row in connection.execute("PRAGMA table_info(messages)")]
    assert "date_utc" in columns
    row = connection.execute(
        "SELECT date_utc FROM messages WHERE subject = 'Participant test'"
    ).fetchone()
    assert row[0] == _epoch(2026, 7, 21, 14)
    parts = connection.execute(
        "SELECT address, role FROM participants ORDER BY address, role"
    ).fetchall()
    assert parts == [
        ("alice@example.com", "to"),
        ("bob@example.com", "to"),
        ("carol@example.com", "cc"),
        ("sender@example.com", "from"),
    ]
    connection.close()


def test_search_participant_flag_in_help() -> None:
    output = _strip_ansi(runner.invoke(app, ["index", "search", "--help"]).output)
    assert "--participant" in output


def test_search_by_participant_cli(tmp_path: Path) -> None:
    exports = _import_indicators(tmp_path)
    index_db.build_index(exports)
    result = runner.invoke(
        app,
        [
            "index",
            "search",
            "--exports-dir",
            str(exports),
            "--participant",
            "other@example.com",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Indicator two" in result.output
    assert "Indicator one" not in result.output
