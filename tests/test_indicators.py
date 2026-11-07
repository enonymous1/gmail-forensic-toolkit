"""Structured indicators: extraction, frontmatter, journal, index v5,
search filters, stats, and restore preservation."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gmail_toolkit import index_db
from gmail_toolkit.cli import mbox as mbox_module
from gmail_toolkit.cli.main import app
from gmail_toolkit.indicators import (
    attachment_sha256,
    extract_domains,
    extract_indicators,
    extract_ips,
    extract_urls,
    sha256_hex,
)
from gmail_toolkit.mbox_parser import AttachmentMeta, parse_message
from gmail_toolkit.process_email import read_report_frontmatter

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

PDF_SHA256 = "e5c62df5dab5c87b6a015ef3d43597074d1eec433b15f51aec63b8582d0e4ab4"

_IND_MBOX = """From sender@example.com Mon Jul 21 10:00:00 2026
Message-ID: <ind1@example.com>
From: Fictional Sender <sender@example.com>
Date: Mon, 21 Jul 2026 10:00:00 -0400
Subject: Indicator one
To: recipient@example.com
Received: from mail.example.com ([203.0.113.7]) by mx.example.com
Received: from mail6.example.com ([2001:db8::1]) by mx.example.com
Content-Type: multipart/mixed; boundary="IND1"

--IND1
Content-Type: text/plain; charset="utf-8"

See https://example.com/reset?token=abc for details.
--IND1
Content-Type: text/html; charset="utf-8"

<html><body><p><a href="https://evil.example.org/path">click</a> and <a href="https://example.com/page">page</a></p></body></html>
--IND1
Content-Type: application/pdf; name="report.pdf"
Content-Transfer-Encoding: base64
Content-Disposition: attachment; filename="report.pdf"

JVBERi0xLjQK
--IND1--

From other@example.com Mon Jul 21 10:05:00 2026
Message-ID: <ind2@example.com>
From: Other Sender <other@example.com>
Date: Mon, 21 Jul 2026 10:05:00 -0400
Subject: Indicator two
To: recipient@example.com
Received: from relay.example.net ([198.51.100.23]) by mx.example.com
Content-Type: text/plain; charset="utf-8"

Visit https://other.net/x (see the guide) and https://other.net/x again.
"""


@pytest.fixture
def ind_mbox(tmp_path: Path) -> Path:
    path = tmp_path / "ind.mbox"
    path.write_text(_IND_MBOX, encoding="utf-8")
    return path


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


# --- Unit: URL extraction ---


def test_extract_urls_plain_text() -> None:
    text = (
        "See https://example.com/reset?token=abc for details, "
        "also https://example.com/reset?token=abc again. "
        "Trailing https://example.com/page. and (https://example.com/wiki/A_(b)) "
        "and https://example.com/unbalanced) plus mailto:alice@example.com "
        "and /relative/path."
    )
    assert extract_urls(text) == [
        "https://example.com/page",
        "https://example.com/reset?token=abc",
        "https://example.com/unbalanced",
        "https://example.com/wiki/A_(b)",
    ]


def test_extract_urls_html_href_src() -> None:
    html = (
        '<p><a href="https://evil.example.org/path?a=1&amp;b=2">x</a>'
        "<img src='https://cdn.example.com/i.png'>"
        '<a href="javascript:alert(1)">bad</a>'
        '<a href="mailto:alice@example.com">mail</a></p>'
    )
    assert extract_urls(html) == [
        "https://cdn.example.com/i.png",
        "https://evil.example.org/path?a=1&b=2",
    ]


def test_extract_domains() -> None:
    assert extract_domains(
        [
            "https://EXAMPLE.com:8443/a",
            "https://www.evil.example.org/path",
            "https://other.net/x",
            "not a url",
        ]
    ) == ["example.com", "other.net", "www.evil.example.org"]


# --- Unit: IP extraction ---


def test_extract_ips() -> None:
    text = (
        "Received: from mail.example.com ([203.0.113.7]) by mx; "
        "from mail6 ([2001:db8::1]) by mx; "
        "bad 999.1.1.1 and version 10.2.3 and [12:34] and 198.51.100.23."
    )
    assert extract_ips(text) == ["198.51.100.23", "2001:db8::1", "203.0.113.7"]


# --- Unit: attachment hashes ---


def test_attachment_sha256() -> None:
    assert sha256_hex(b"%PDF-1.4\n") == PDF_SHA256
    assert attachment_sha256(
        [
            AttachmentMeta(
                filename="report.pdf",
                content_type="application/pdf",
                size_bytes=9,
                data=b"%PDF-1.4\n",
            ),
            AttachmentMeta(
                filename=None, content_type="text/plain", size_bytes=0, data=b""
            ),
        ]
    ) == [
        f"report.pdf (sha256: {PDF_SHA256})",
        "(unnamed) (sha256: "
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855)",
    ]


# --- Unit: end-to-end extraction from a parsed message ---


def test_extract_indicators_end_to_end(ind_mbox: Path) -> None:
    gen = mbox_module.iter_mbox(ind_mbox)
    messages = list(gen)
    gen.close()
    assert len(messages) == 2
    first = extract_indicators(parse_message(messages[0]))
    assert first.urls == [
        "https://evil.example.org/path",
        "https://example.com/page",
        "https://example.com/reset?token=abc",
    ]
    assert first.domains == ["evil.example.org", "example.com"]
    assert first.ips == ["2001:db8::1", "203.0.113.7"]
    assert first.attachment_sha256 == [f"report.pdf (sha256: {PDF_SHA256})"]
    second = extract_indicators(parse_message(messages[1]))
    assert second.urls == ["https://other.net/x"]
    assert second.domains == ["other.net"]
    assert second.ips == ["198.51.100.23"]
    assert second.attachment_sha256 == []


# --- Import: frontmatter + journal ---


def test_import_writes_indicator_frontmatter(tmp_path: Path, ind_mbox: Path) -> None:
    exports = tmp_path / "exports"
    counts = mbox_module.import_mbox(ind_mbox, exports)
    assert counts["imported"] == 2
    reports = sorted(exports.rglob("*.md"))
    assert len(reports) == 2
    by_subject = {
        read_report_frontmatter(path)["Subject"]: read_report_frontmatter(path)
        for path in reports
    }
    first = by_subject["Indicator one"]
    assert first["Urls"] == [
        "https://evil.example.org/path",
        "https://example.com/page",
        "https://example.com/reset?token=abc",
    ]
    assert first["Domains"] == ["evil.example.org", "example.com"]
    assert first["IPs"] == ["2001:db8::1", "203.0.113.7"]
    assert first["AttachmentSha256"] == [f"report.pdf (sha256: {PDF_SHA256})"]
    second = by_subject["Indicator two"]
    assert second["Urls"] == ["https://other.net/x"]
    assert second["Domains"] == ["other.net"]
    assert second["IPs"] == ["198.51.100.23"]
    assert second["AttachmentSha256"] == []


def test_import_journal_carries_attachment_sha256(
    tmp_path: Path, ind_mbox: Path
) -> None:
    exports = tmp_path / "exports"
    log = tmp_path / "import.jsonl"
    mbox_module.import_mbox(ind_mbox, exports, log_path=log)
    records = [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["event"] == "message"
    ]
    assert records[0]["attachments"][0]["sha256"] == PDF_SHA256
    assert records[1]["attachments"] == []


# --- Index: schema v5, search filters, stats ---


def test_index_schema_v5_indicator_columns(tmp_path: Path, ind_mbox: Path) -> None:
    exports = tmp_path / "exports"
    mbox_module.import_mbox(ind_mbox, exports)
    counts = index_db.build_index(exports)
    assert counts["messages"] == 2
    db = exports / "index.db"
    connection = sqlite3.connect(db)
    version = connection.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert version == "6"
    columns = [row[1] for row in connection.execute("PRAGMA table_info(messages)")]
    for column in ("urls", "domains", "ips", "attachment_sha256"):
        assert column in columns
    row = connection.execute(
        "SELECT urls, domains, ips, attachment_sha256 FROM messages"
        " WHERE subject = 'Indicator one'"
    ).fetchone()
    assert json.loads(row[0]) == [
        "https://evil.example.org/path",
        "https://example.com/page",
        "https://example.com/reset?token=abc",
    ]
    assert json.loads(row[1]) == ["evil.example.org", "example.com"]
    assert json.loads(row[2]) == ["2001:db8::1", "203.0.113.7"]
    assert json.loads(row[3]) == [f"report.pdf (sha256: {PDF_SHA256})"]
    connection.close()


def test_index_search_indicator_filters(tmp_path: Path, ind_mbox: Path) -> None:
    exports = tmp_path / "exports"
    mbox_module.import_mbox(ind_mbox, exports)
    index_db.build_index(exports)
    db = exports / "index.db"
    by_domain = index_db.search_index(db, "", domain="evil.example.org")
    assert [r["subject"] for r in by_domain] == ["Indicator one"]
    # Exact value only: evil.example.org must not match not-evil.example.org.
    assert index_db.search_index(db, "", domain="not-evil.example.org") == []
    assert index_db.search_index(db, "", domain="EXAMPLE.ORG") == []
    by_ip = index_db.search_index(db, "", ip="203.0.113.7")
    assert [r["subject"] for r in by_ip] == ["Indicator one"]
    by_url = index_db.search_index(db, "", url="https://example.com/reset?token=abc")
    assert [r["subject"] for r in by_url] == ["Indicator one"]
    by_hash = index_db.search_index(db, "", sha=PDF_SHA256)
    assert [r["subject"] for r in by_hash] == ["Indicator one"]
    by_prefix = index_db.search_index(db, "", sha=PDF_SHA256[:12])
    assert [r["subject"] for r in by_prefix] == ["Indicator one"]
    # Filters narrow a full-text search too.
    combined = index_db.search_index(db, "Indicator", domain="other.net")
    assert [r["subject"] for r in combined] == ["Indicator two"]
    # No terms and no filters match nothing.
    assert index_db.search_index(db, "") == []


def test_index_stats_top_indicators(tmp_path: Path, ind_mbox: Path) -> None:
    exports = tmp_path / "exports"
    mbox_module.import_mbox(ind_mbox, exports)
    index_db.build_index(exports)
    data = index_db.index_stats(exports / "index.db")
    assert data["unique_domains"] == 3
    assert data["unique_ips"] == 3
    assert data["top_domains"] == [
        ("evil.example.org", 1),
        ("example.com", 1),
        ("other.net", 1),
    ]
    assert data["top_ips"] == [
        ("198.51.100.23", 1),
        ("2001:db8::1", 1),
        ("203.0.113.7", 1),
    ]


def test_update_rebuilds_v4_database(tmp_path: Path) -> None:
    exports_dir = tmp_path / "exports"
    sender_dir = exports_dir / "Example" / "sender_at_example_com"
    sender_dir.mkdir(parents=True)
    (sender_dir / "2026-07-21_1000_Test.md").write_text(
        "---\nBrand: Example\nSender: x\nSubject: Test\n"
        "MessageID: v4\nDate: 2026-07-21 10:00:00\n---\n\nBody\n",
        encoding="utf-8",
    )
    db = exports_dir / "index.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO meta VALUES ('schema_version', '4')")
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
    for column in ("urls", "domains", "ips", "attachment_sha256"):
        assert column in columns
    connection.close()


# --- Restore: indicators survive a rebuild ---


def test_restore_preserves_indicators(tmp_path: Path) -> None:
    from tests.conftest import make_payload

    exports = tmp_path / "exports"
    sender_dir = exports / "Example" / "sender_at_example_com"
    sender_dir.mkdir(parents=True)
    source_dir = sender_dir / "SourceFiles"
    source_dir.mkdir()
    (source_dir / "2026-07-21_1000_Test.json").write_text(
        json.dumps(make_payload()), encoding="utf-8"
    )
    (sender_dir / "2026-07-21_1000_Test.md").write_text(
        "---\n"
        "Brand: Example\n"
        "Sender: Fictional Sender <sender@example.com>\n"
        "Urls:\n"
        "- https://example.com/page\n"
        "Domains:\n"
        "- example.com\n"
        "IPs:\n"
        "- 203.0.113.7\n"
        "AttachmentSha256:\n"
        f'- "report.pdf (sha256: {PDF_SHA256})"\n'
        "---\n\nBody\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["restore", "rebuild", str(exports)])
    assert result.exit_code == 0, result.output
    frontmatter = read_report_frontmatter(sender_dir / "2026-07-21_1000_Test.md")
    assert frontmatter["Urls"] == ["https://example.com/page"]
    assert frontmatter["Domains"] == ["example.com"]
    assert frontmatter["IPs"] == ["203.0.113.7"]
    assert frontmatter["AttachmentSha256"] == [f"report.pdf (sha256: {PDF_SHA256})"]


# --- CLI: search flags in help ---


def test_search_flags_in_help() -> None:
    output = _strip_ansi(runner.invoke(app, ["index", "search", "--help"]).output)
    for flag in ("--domain", "--ip", "--url", "--hash"):
        assert flag in output


def test_search_cli_indicator_only(
    tmp_path: Path, ind_mbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        exports = tmp_path / "exports"
        mbox_module.import_mbox(ind_mbox, exports)
        index_db.build_index(exports)
        result = runner.invoke(
            app,
            [
                "index",
                "search",
                "--exports-dir",
                "exports",
                "--domain",
                "other.net",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Indicator two" in result.output
        assert "Indicator one" not in result.output
        stats = runner.invoke(app, ["index", "stats", "--exports-dir", "exports"])
        assert stats.exit_code == 0, stats.output
        assert "Top domains:" in stats.output
        assert "Top IPs:" in stats.output
        assert "Indicators: 3 unique domain(s), 3 unique IP(s)" in stats.output
