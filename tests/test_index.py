"""Index tests: build/update/search/stats over generated reports.

Reports are built with the real ``generate_forensic_markdown`` so the
index's report parser stays pinned to the generator's format: if the
format changes, these tests fail loudly instead of silently indexing
nothing.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from gmail_toolkit import index_db
from gmail_toolkit.cli.main import app
from gmail_toolkit.paths import ensure_directory
from gmail_toolkit.process_email import EmailData, generate_forensic_markdown

runner = CliRunner()


def _make_report(
    *,
    sender: str,
    subject: str,
    date: datetime | None,
    brand: str,
    body_html: str = "",
    body_plain: str = "",
    message_id: str,
    labelids: list[str] | None = None,
) -> str:
    headers = {"subject": subject, "from": sender, "to": "recipient@example.com"}
    if labelids is not None:
        headers["labelids"] = labelids
    data: EmailData = {
        "id": message_id,
        "gmail_id": None,
        "subject": subject,
        "sender": sender,
        "date": date,
        "body_html": body_html,
        "body_plain": body_plain,
        "headers": headers,
        "raw_json": {},
    }
    return generate_forensic_markdown(data, brand)


@pytest.fixture
def exports_dir(tmp_path: Path) -> Path:
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Example" / "sender_at_example_com")
    (sender_dir / "2026-07-21_1000_Meeting.md").write_text(
        _make_report(
            sender="Fictional Sender <sender@example.com>",
            subject="Security alert: meeting invite",
            date=datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
            brand="Example",
            body_html=(
                "<h1>Hello</h1><p>quarterly budgets and forecasts</p>"
                "<img src='https://tracker.example/pixel.gif' width='1' height='1'>"
            ),
            message_id="msg-1",
        ),
        encoding="utf-8",
    )
    (sender_dir / "2026-07-22_0900_Newsletter.md").write_text(
        _make_report(
            sender="Fictional Sender <sender@example.com>",
            subject="Weekly newsletter",
            date=datetime(2026, 7, 22, 9, 0, tzinfo=timezone.utc),
            brand="Example",
            body_plain="garden news",
            message_id="msg-2",
        ),
        encoding="utf-8",
    )
    other_dir = ensure_directory(root / "Other" / "other_at_example_com")
    (other_dir / "nodate_Note.md").write_text(
        _make_report(
            sender="Other Sender <other@example.com>",
            subject="Undated note",
            date=None,
            brand="Other",
            body_plain="something about budgets",
            message_id="msg-3",
        ),
        encoding="utf-8",
    )
    labels_dir = ensure_directory(root / "labels")
    (labels_dir / "labels.json").write_text(
        json.dumps(
            [
                {"id": "INBOX", "name": "INBOX", "type": "system", "messagesTotal": 42},
                {"id": "Label_1", "name": "Example", "type": "user"},
            ]
        ),
        encoding="utf-8",
    )
    ensure_directory(root / "calendar")
    with (root / "calendar" / "calendars.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=["Calendar Name", "Calendar ID"])
        writer.writeheader()
        writer.writerow(
            {"Calendar Name": "Fictional Calendar", "Calendar ID": "primary"}
        )
    events_dir = ensure_directory(root / "calendar" / "events" / "primary")
    with (events_dir / "events.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["Event Name", "Start Time", "End Time", "Description"]
        )
        writer.writeheader()
        writer.writerow(
            {
                "Event Name": "Fictional Standup",
                "Start Time": "2026-10-28T09:00:00-04:00",
                "End Time": "2026-10-28T09:30:00-04:00",
                "Description": "Daily sync",
            }
        )
    return root


def test_build_search_and_stats(exports_dir: Path, tmp_path: Path) -> None:
    db = tmp_path / "index.db"
    counts = index_db.build_index(exports_dir, db)
    assert counts == {"messages": 3, "labels": 2, "events": 1}
    assert db.exists()

    found = index_db.search_index(db, "budgets")
    assert {row["report_path"] for row in found} == {
        "Example/sender_at_example_com/2026-07-21_1000_Meeting.md",
        "Other/other_at_example_com/nodate_Note.md",
    }
    assert all("budgets" in row["snippet"].lower() for row in found)
    assert index_db.search_index(db, "budgets", brand="Other")[0]["subject"] == (
        "Undated note"
    )
    assert index_db.search_index(db, "nosuchterm") == []
    # FTS operators in the query are dropped, not interpreted: this
    # neither crashes nor returns everything.
    assert index_db.search_index(db, '" OR 1=1 --') == []

    stats = index_db.index_stats(db)
    assert stats["messages"] == 3
    assert stats["labels"] == 2
    assert stats["events"] == 1
    assert dict(stats["by_brand"]) == {"Example": 2, "Other": 1}
    assert dict(stats["by_type"])["Meeting"] == 1
    assert sum(count for _name, count in stats["by_type"]) == 3
    assert stats["tracking_pixels"] == 1
    assert stats["tracking_links"] == 0
    assert stats["top_senders"][0] == (
        "Fictional Sender <sender@example.com>",
        2,
    )
    assert stats["date_span"] == ("2026-07-21 10:00:00", "2026-07-22 09:00:00")


def test_update_is_incremental(exports_dir: Path, tmp_path: Path) -> None:
    db = tmp_path / "index.db"
    index_db.build_index(exports_dir, db)
    sender_dir = exports_dir / "Example" / "sender_at_example_com"
    (sender_dir / "2026-07-23_0800_Extra.md").write_text(
        _make_report(
            sender="Fictional Sender <sender@example.com>",
            subject="Extra report",
            date=datetime(2026, 7, 23, 8, 0, tzinfo=timezone.utc),
            brand="Example",
            body_plain="zebra stripes",
            message_id="msg-4",
        ),
        encoding="utf-8",
    )
    counts = index_db.update_index(exports_dir, db)
    assert counts["added"] == 1
    assert counts["updated"] == 0
    assert counts["removed"] == 0
    assert counts["messages"] == 4
    assert index_db.search_index(db, "zebra")[0]["subject"] == "Extra report"

    meeting = sender_dir / "2026-07-21_1000_Meeting.md"
    meeting.write_text(
        meeting.read_text(encoding="utf-8") + "\nAdditional budget notes.\n",
        encoding="utf-8",
    )
    future = time.time() + 60
    os.utime(meeting, (future, future))
    counts = index_db.update_index(exports_dir, db)
    assert counts["updated"] == 1
    assert counts["added"] == 0
    assert counts["removed"] == 0

    (exports_dir / "Other" / "other_at_example_com" / "nodate_Note.md").unlink()
    counts = index_db.update_index(exports_dir, db)
    assert counts["removed"] == 1
    assert counts["messages"] == 3
    assert index_db.search_index(db, "something about budgets") == []


def test_update_without_db_builds(exports_dir: Path, tmp_path: Path) -> None:
    counts = index_db.update_index(exports_dir, tmp_path / "fresh.db")
    assert counts["added"] == 3
    assert counts["messages"] == 3


def test_missing_paths_raise(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        index_db.build_index(tmp_path / "no-exports", tmp_path / "x.db")
    with pytest.raises(FileNotFoundError):
        index_db.search_index(tmp_path / "no.db", "budgets")
    with pytest.raises(FileNotFoundError):
        index_db.index_stats(tmp_path / "no.db")


def _all_output(result) -> str:
    """Stdout + stderr, tolerating Click versions that separate them."""
    err = getattr(result, "stderr", "")
    if isinstance(err, bytes):
        err = err.decode("utf-8", errors="replace")
    return result.output + err


def test_index_cli(
    exports_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert runner.invoke(app, ["index", "build", "--help"]).exit_code == 0
    assert runner.invoke(app, ["index", "search", "--help"]).exit_code == 0
    assert runner.invoke(app, ["index", "stats", "--help"]).exit_code == 0
    missing = runner.invoke(
        app, ["index", "search", "budgets", "--db", str(tmp_path / "no.db")]
    )
    assert missing.exit_code != 0
    assert "No index found" in _all_output(missing)

    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["index", "build", "--exports-dir", "exports"])
    assert result.exit_code == 0, result.output
    assert "Indexed 3 message(s)" in result.output
    db = tmp_path / "exports" / "index.db"
    assert db.exists()
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["index", "search", "budgets"])
    assert result.exit_code == 0, result.output
    assert "Security alert: meeting invite" in result.output
    assert "Undated note" in result.output
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["index", "stats"])
    assert result.exit_code == 0, result.output
    assert "Messages: 3" in result.output
    assert "Example: 2" in result.output


def test_schema_v2_columns(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Example" / "sender_at_example_com")
    data: EmailData = {
        "id": "msg-v2",
        "gmail_id": None,
        "subject": "Threaded message",
        "sender": "Fictional Sender <sender@example.com>",
        "date": datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
        "body_html": "",
        "body_plain": "thread body",
        "headers": {
            "subject": "Threaded message",
            "from": "Fictional Sender <sender@example.com>",
            "to": "recipient@example.com",
            "cc": "copy@example.com",
            "labelids": ["INBOX", "IMPORTANT"],
            "in-reply-to": "<parent@example.com>",
            "references": "<a@example.com> <b@example.com>",
            "reply-to": "Reply Name <reply@example.com>",
            "authentication-results": "example.com; spf=pass",
        },
        "raw_json": {},
    }
    report = generate_forensic_markdown(
        data,
        "Example",
        extra_frontmatter={
            "SourceFile": "All Mail.mbox",
            "Attachments": ["report.pdf (application/pdf, 1234 bytes)"],
        },
    )
    (sender_dir / "2026-07-21_1000_Threaded.md").write_text(report, encoding="utf-8")
    index_db.build_index(root)
    connection = sqlite3.connect(root / "index.db")
    connection.row_factory = sqlite3.Row
    row = connection.execute("SELECT * FROM messages").fetchone()
    assert row["recipients_to"] == "recipient@example.com"
    assert row["recipients_cc"] == "copy@example.com"
    assert json.loads(row["labels"]) == ["INBOX", "IMPORTANT"]
    assert row["attachment_count"] == 1
    assert json.loads(row["attachment_names"]) == [
        "report.pdf (application/pdf, 1234 bytes)"
    ]
    assert row["source_file"] == "All Mail.mbox"
    assert row["in_reply_to"] == "<parent@example.com>"
    assert row["references_header"] == "<a@example.com> <b@example.com>"
    assert row["reply_to"] == "Reply Name <reply@example.com>"
    assert row["auth_results"] == "example.com; spf=pass"
    version = connection.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert version == "7"
    connection.close()


def test_old_format_report_gets_v2_defaults(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Example" / "sender_at_example_com")
    (sender_dir / "2026-07-21_1000_Old.md").write_text(
        "---\n"
        "Brand: Example\n"
        "Sender: Fictional Sender <sender@example.com>\n"
        "ToolkitVersion: 2.5.0\n"
        "Date: '2026-07-21 10:00:00'\n"
        "Timezone: '-0400'\n"
        "Subject: 'Old report'\n"
        "MessageID: msg-old\n"
        "Type: Meeting\n"
        "Scope: Direct (1:1)\n"
        "---\n\n"
        "> [!INFO] **Forensic Classification**\n"
        "> - **Tracking**: Pixels: 0, Links: 0\n"
        "---\n\n"
        "old body\n",
        encoding="utf-8",
    )
    index_db.build_index(root)
    connection = sqlite3.connect(root / "index.db")
    connection.row_factory = sqlite3.Row
    row = connection.execute("SELECT * FROM messages").fetchone()
    assert row["recipients_to"] == ""
    assert row["labels"] == "[]"
    assert row["attachment_count"] == 0
    assert row["source_file"] == ""
    connection.close()


def test_update_rebuilds_v1_database(tmp_path: Path, exports_dir: Path) -> None:
    db = exports_dir / "index.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    connection.execute(
        "CREATE TABLE messages ("
        "report_path TEXT PRIMARY KEY, message_id TEXT, brand TEXT, "
        "sender TEXT, subject TEXT, date TEXT, type TEXT, scope TEXT, "
        "timezone TEXT, tracking_pixels INTEGER, tracking_links INTEGER, "
        "mtime REAL, size INTEGER)"
    )
    connection.commit()
    connection.close()
    counts = index_db.update_index(exports_dir)
    assert counts["messages"] == 3
    connection = sqlite3.connect(db)
    version = connection.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert version == "7"
    columns = [row[1] for row in connection.execute("PRAGMA table_info(messages)")]
    assert "labels" in columns
    assert "source_file" in columns
    connection.close()


def test_schema_v3_attachment_paths(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Example" / "sender_at_example_com")
    data: EmailData = {
        "id": "msg-v3",
        "gmail_id": None,
        "subject": "With extracted attachment",
        "sender": "Fictional Sender <sender@example.com>",
        "date": datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
        "body_html": "",
        "body_plain": "body",
        "headers": {"subject": "With extracted attachment", "from": "x"},
        "raw_json": {},
    }
    report = generate_forensic_markdown(
        data,
        "Example",
        extra_frontmatter={
            "SourceFile": "All Mail.mbox",
            "Attachments": ["report.pdf (application/pdf, 9 bytes)"],
            "AttachmentPaths": [
                "2026-07-21_1000_With extracted attachment.attachments/report.pdf"
            ],
        },
    )
    (sender_dir / "2026-07-21_1000_With.md").write_text(report, encoding="utf-8")
    index_db.build_index(root)
    connection = sqlite3.connect(root / "index.db")
    connection.row_factory = sqlite3.Row
    row = connection.execute("SELECT * FROM messages").fetchone()
    assert json.loads(row["attachment_paths"]) == [
        "2026-07-21_1000_With extracted attachment.attachments/report.pdf"
    ]
    version = connection.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert version == "7"
    connection.close()


def test_update_rebuilds_v2_database(tmp_path: Path, exports_dir: Path) -> None:
    db = exports_dir / "index.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO meta VALUES ('schema_version', '2')")
    connection.execute(
        "CREATE TABLE messages ("
        "report_path TEXT PRIMARY KEY, message_id TEXT, brand TEXT, "
        "sender TEXT, subject TEXT, date TEXT, type TEXT, scope TEXT, "
        "timezone TEXT, tracking_pixels INTEGER, tracking_links INTEGER, "
        "recipients_to TEXT, recipients_cc TEXT, labels TEXT, "
        "attachment_count INTEGER, attachment_names TEXT, "
        "source_file TEXT, in_reply_to TEXT, references_header TEXT, "
        "reply_to TEXT, auth_results TEXT, mtime REAL, size INTEGER)"
    )
    connection.commit()
    connection.close()
    counts = index_db.update_index(exports_dir)
    assert counts["messages"] == 3
    connection = sqlite3.connect(db)
    version = connection.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert version == "7"
    columns = [row[1] for row in connection.execute("PRAGMA table_info(messages)")]
    assert "attachment_paths" in columns
    connection.close()


def _labelled_exports(tmp_path: Path) -> Path:
    """Four reports: INBOX+IMPORTANT, Work, Homework, and unlabelled."""
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Example" / "sender_at_example_com")
    specs = (
        (
            "2026-07-21_1000_Inbox.md",
            "Inbox message",
            "alpha",
            "lbl-1",
            ["INBOX", "IMPORTANT"],
        ),
        ("2026-07-22_0900_Work.md", "Work message", "beta", "lbl-2", ["Work"]),
        (
            "2026-07-23_0900_Homework.md",
            "Homework message",
            "gamma",
            "lbl-3",
            ["Homework"],
        ),
        ("2026-07-24_0900_Unlabelled.md", "Unlabelled message", "delta", "lbl-4", None),
    )
    for filename, subject, body, message_id, labelids in specs:
        (sender_dir / filename).write_text(
            _make_report(
                sender="Fictional Sender <sender@example.com>",
                subject=subject,
                date=datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
                brand="Example",
                body_plain=body,
                message_id=message_id,
                labelids=labelids,
            ),
            encoding="utf-8",
        )
    index_db.build_index(root)
    return root


def test_search_by_label(tmp_path: Path) -> None:
    root = _labelled_exports(tmp_path)
    db = root / "index.db"
    # Exact label, filter-only pivot.
    assert [r["subject"] for r in index_db.search_index(db, label="INBOX")] == [
        "Inbox message"
    ]
    # ASCII case-insensitive: lowercase matches the stored "INBOX".
    assert [r["subject"] for r in index_db.search_index(db, label="inbox")] == [
        "Inbox message"
    ]
    # Exact, not substring: "Work" does not match "Homework".
    assert [r["subject"] for r in index_db.search_index(db, label="Work")] == [
        "Work message"
    ]
    assert index_db.search_index(db, label="Home") == []
    assert index_db.search_index(db, label="NoSuchLabel") == []
    # Combined with search terms (the FTS path) and with another filter.
    assert [
        r["subject"] for r in index_db.search_index(db, "alpha", label="INBOX")
    ] == ["Inbox message"]
    assert index_db.search_index(db, "beta", label="INBOX") == []
    assert [
        r["subject"] for r in index_db.search_index(db, label="INBOX", brand="Example")
    ] == ["Inbox message"]
    assert index_db.search_index(db, label="INBOX", brand="Other") == []


def test_search_label_cli(tmp_path: Path) -> None:
    root = _labelled_exports(tmp_path)
    result = runner.invoke(
        app, ["index", "search", "--exports-dir", str(root), "--label", "inbox"]
    )
    assert result.exit_code == 0, result.output
    assert "Inbox message" in result.output
    assert "Work message" not in result.output
    result = runner.invoke(
        app,
        ["index", "search", "--exports-dir", str(root), "--label", "NoSuchLabel"],
    )
    assert result.exit_code == 0, result.output
    assert "No matches." in result.output


def test_search_label_flag_in_help() -> None:
    result = runner.invoke(app, ["index", "search", "--help"])
    assert result.exit_code == 0, result.output
    assert "--label" in _strip_ansi(result.output)


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _many_reports(tmp_path: Path, count: int, start: int = 0) -> Path:
    """``count`` reports in one brand dir, for progress/cadence tests."""
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Example" / "sender_at_example_com")
    for i in range(start, start + count):
        (sender_dir / f"2026-07-21_1000_Report{i:04d}.md").write_text(
            _make_report(
                sender="Fictional Sender <sender@example.com>",
                subject=f"Report {i:04d}",
                date=datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
                brand="Example",
                body_plain=f"body {i}",
                message_id=f"prog-{i}",
            ),
            encoding="utf-8",
        )
    return root


def test_build_index_progress(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 2500)
    calls: list[tuple[int, int]] = []
    counts = index_db.build_index(
        root, progress=lambda done, total: calls.append((done, total))
    )
    assert counts["messages"] == 2500
    # The scale first, then every 1,000 parsed reports.
    assert calls == [(0, 2500), (1000, 2500), (2000, 2500)]


def test_update_index_progress(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 100)
    index_db.build_index(root)
    _many_reports(tmp_path, 1500, start=100)
    calls: list[tuple[int, int]] = []
    counts = index_db.update_index(
        root, progress=lambda done, total: calls.append((done, total))
    )
    assert counts["added"] == 1500
    assert counts["messages"] == 1600
    # The total is the reports that actually need parsing, not all of them.
    assert calls == [(0, 1500), (1000, 1500)]
    # Nothing to do: one call with a zero total, and no parsing.
    calls.clear()
    counts = index_db.update_index(
        root, progress=lambda done, total: calls.append((done, total))
    )
    assert counts["added"] == 0 and counts["updated"] == 0
    assert calls == [(0, 0)]


def test_build_cli_progress_and_quiet(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 1500)
    result = runner.invoke(app, ["index", "build", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    combined = result.output + getattr(result, "stderr", "")
    assert "Indexing 1,500 report(s)..." in combined
    assert "1,000 / 1,500 (67%)" in combined
    assert "Indexed 1500 message(s)" in result.output
    # --quiet suppresses the progress lines, not the summary.
    root2 = _many_reports(tmp_path / "second", 100)
    result = runner.invoke(
        app, ["index", "build", "--exports-dir", str(root2), "--quiet"]
    )
    assert result.exit_code == 0, result.output
    combined = result.output + getattr(result, "stderr", "")
    assert "Indexing" not in combined
    assert "Indexed 100 message(s)" in result.output


def test_yaml_load_matches_safe_load() -> None:
    # The gnarly values frontmatter actually carries: a sha256 value
    # that must stay a string, lists, a colon in a quoted subject,
    # empty strings, and unicode.
    frontmatter = yaml.safe_dump(
        {
            "Brand": "Example",
            "Sender": "Fictional Sender <sender@example.com>",
            "Subject": "Re: budget: Q3 (final)",
            "AttachmentSha256": ["report.pdf (sha256: " + "a" * 64 + ")"],
            "Urls": ["https://example.com/a?b=1&c=2"],
            "Domains": ["example.com"],
            "Labels": ["INBOX", "Work"],
            "Cc": "",
            "Notes": "café ☕",
        },
        sort_keys=False,
    )
    assert index_db._yaml_load(frontmatter) == yaml.safe_load(frontmatter)


def test_yaml_load_falls_back_without_c_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(yaml, "CSafeLoader", None, raising=False)
    text = yaml.safe_dump({"Subject": "fallback", "Labels": ["INBOX"]})
    assert index_db._yaml_load(text) == {"Subject": "fallback", "Labels": ["INBOX"]}


def _index_dump(db_path: Path) -> dict[str, list[str]]:
    """Content rows of the index, minus the manifest columns.

    ``mtime``/``size`` differ between two builds of the same reports,
    so they are excluded; everything else must match exactly.
    """
    connection = sqlite3.connect(db_path)
    try:
        columns = [
            row[1]
            for row in connection.execute("PRAGMA table_info(messages)")
            if row[1] not in ("mtime", "size")
        ]
        return {
            "messages": sorted(
                repr(row)
                for row in connection.execute(
                    f"SELECT {', '.join(columns)} FROM messages"
                )
            ),
            "messages_fts": sorted(
                repr(row) for row in connection.execute("SELECT * FROM messages_fts")
            ),
            "participants": sorted(
                repr(row) for row in connection.execute("SELECT * FROM participants")
            ),
        }
    finally:
        connection.close()


def test_build_index_c_loader_matches_safe_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _many_reports(tmp_path, 500)
    index_db.build_index(root, root / "c.db")
    monkeypatch.setattr(index_db, "_yaml_load", yaml.safe_load)
    index_db.build_index(root, root / "py.db")
    assert _index_dump(root / "c.db") == _index_dump(root / "py.db")


def test_build_index_parallel_matches_sequential(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 2500)
    calls: list[tuple[int, int]] = []
    counts = index_db.build_index(
        root,
        root / "par.db",
        progress=lambda done, total: calls.append((done, total)),
        workers=2,
    )
    assert counts["messages"] == 2500
    assert calls == [(0, 2500), (1000, 2500), (2000, 2500)]
    index_db.build_index(root, root / "seq.db")
    assert _index_dump(root / "par.db") == _index_dump(root / "seq.db")


def test_build_index_parallel_pool_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _many_reports(tmp_path, 500)

    def _boom(*args: object, **kwargs: object) -> None:
        raise OSError("no pool")

    monkeypatch.setattr(index_db, "ProcessPoolExecutor", _boom)
    counts = index_db.build_index(root, workers=4)
    assert counts["messages"] == 500


def test_build_index_periodic_commits_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _many_reports(tmp_path, 1500)
    monkeypatch.setattr(index_db, "_COMMIT_EVERY", 500)
    counts = index_db.build_index(root, root / "part.db")
    assert counts["messages"] == 1500
    # Simulate a build killed after 1,000 reports: drop the last 500.
    connection = sqlite3.connect(root / "part.db")
    try:
        victims = [
            row[0]
            for row in connection.execute(
                "SELECT report_path FROM messages ORDER BY report_path DESC LIMIT 500"
            )
        ]
        connection.executemany(
            "DELETE FROM messages WHERE report_path = ?",
            [(report_path,) for report_path in victims],
        )
        connection.commit()
    finally:
        connection.close()
    # `index update` completes the partial index.
    counts = index_db.update_index(root, root / "part.db")
    assert counts["added"] == 500
    assert counts["messages"] == 1500
    index_db.build_index(root, root / "full.db")
    assert _index_dump(root / "part.db") == _index_dump(root / "full.db")


def test_update_index_parallel(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 100)
    index_db.build_index(root, root / "par.db")
    index_db.build_index(root, root / "seq.db")
    _many_reports(tmp_path, 1500, start=100)
    counts = index_db.update_index(root, root / "par.db", workers=2)
    assert counts["added"] == 1500
    assert counts["messages"] == 1600
    index_db.update_index(root, root / "seq.db")
    assert _index_dump(root / "par.db") == _index_dump(root / "seq.db")


def test_build_cli_workers(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 100)
    result = runner.invoke(
        app, ["index", "build", "--exports-dir", str(root), "--workers", "2"]
    )
    assert result.exit_code == 0, result.output
    assert "Indexed 100 message(s)" in result.output
    result = runner.invoke(
        app, ["index", "build", "--exports-dir", str(root), "--workers", "0"]
    )
    assert result.exit_code != 0
    assert "--workers" in _strip_ansi(result.output)


def test_build_index_fts_search(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 500)
    index_db.build_index(root)
    db = root / "index.db"
    # A body term finds every report; a subject term finds one.
    assert len(index_db.search_index(db, "body", limit=500)) == 500
    found = index_db.search_index(db, "Report 0042")
    assert [row["subject"] for row in found] == ["Report 0042"]
    assert found[0]["snippet"]
    connection = sqlite3.connect(db)
    try:
        messages = connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        indexed = connection.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]
    finally:
        connection.close()
    assert messages == indexed == 500


def test_update_index_rebuilds_fts(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 100)
    index_db.build_index(root)
    _many_reports(tmp_path, 1500, start=100)
    counts = index_db.update_index(root)
    assert counts["added"] == 1500
    db = root / "index.db"
    assert len(index_db.search_index(db, "Report 1599")) == 1
    connection = sqlite3.connect(db)
    try:
        indexed = connection.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]
    finally:
        connection.close()
    assert indexed == 1600


def test_update_index_repairs_empty_fts(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 500)
    index_db.build_index(root)
    db = root / "index.db"
    # Simulate a build killed during its rebuild: messages committed,
    # the search index empty, and the flag never set to complete.
    # An update with nothing to change must still repair it.
    connection = sqlite3.connect(db)
    try:
        connection.execute("DELETE FROM messages_fts")
        connection.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('fts_complete', '0')"
        )
        connection.commit()
    finally:
        connection.close()
    counts = index_db.update_index(root)
    assert counts["added"] == 0 and counts["updated"] == 0
    assert len(index_db.search_index(db, "body", limit=500)) == 500


def test_build_index_parallel_fts_matches_sequential(tmp_path: Path) -> None:
    root = _many_reports(tmp_path, 2500)
    index_db.build_index(root, root / "par.db", workers=2)
    index_db.build_index(root, root / "seq.db")
    assert _index_dump(root / "par.db") == _index_dump(root / "seq.db")
    assert len(index_db.search_index(root / "par.db", "body", limit=2500)) == 2500


def test_update_creates_new_message_indexes(exports_dir: Path, tmp_path: Path) -> None:
    """An update picks up indexes added since the database was built,
    without a full rebuild: drop them, update, and they are back."""
    db = tmp_path / "index.db"
    index_db.build_index(exports_dir, db)
    connection = sqlite3.connect(db)
    for name in ("idx_messages_sender", "idx_messages_brand", "idx_messages_date_utc"):
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (name,),
        ).fetchone()
        connection.execute(f"DROP INDEX {name}")
    connection.commit()
    connection.close()
    index_db.update_index(exports_dir, db)
    connection = sqlite3.connect(db)
    try:
        for name in (
            "idx_messages_sender",
            "idx_messages_brand",
            "idx_messages_date_utc",
        ):
            assert connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (name,),
            ).fetchone()
    finally:
        connection.close()


def test_build_stores_home_summary(exports_dir: Path, tmp_path: Path) -> None:
    """build_index caches the home page aggregates in meta."""
    db = tmp_path / "index.db"
    index_db.build_index(exports_dir, db)
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = 'home_summary'"
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    summary = json.loads(row[0])
    assert summary["reports"] == 3
    assert summary["senders"] == 2
    assert summary["brands"] == 2
    assert summary["days"] == 3
    assert summary["oldest"] == "2026-07-21"
    assert summary["newest"] == "2026-07-22"


def test_update_refreshes_home_summary(exports_dir: Path, tmp_path: Path) -> None:
    """update_index rewrites the cached summary after a change."""
    db = tmp_path / "index.db"
    index_db.build_index(exports_dir, db)
    sender_dir = exports_dir / "Example" / "sender_at_example_com"
    (sender_dir / "2026-07-23_0800_Extra.md").write_text(
        _make_report(
            sender="Fictional Sender <sender@example.com>",
            subject="Extra report",
            date=datetime(2026, 7, 23, 8, 0, tzinfo=timezone.utc),
            brand="Example",
            body_plain="zebra stripes",
            message_id="msg-4",
        ),
        encoding="utf-8",
    )
    index_db.update_index(exports_dir, db)
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = 'home_summary'"
        ).fetchone()
    finally:
        connection.close()
    summary = json.loads(row[0])
    assert summary["reports"] == 4
    assert summary["days"] == 4
    assert summary["newest"] == "2026-07-23"
