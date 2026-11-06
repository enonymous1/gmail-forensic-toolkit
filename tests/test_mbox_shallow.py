"""Shallow preview tests: the default scan reads headers and MIME
structure only, so its reported values must match the full parse
except for the two documented estimates (raw sizes, no-ID dedupe)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from gmail_toolkit.cli import mbox as mbox_module
from gmail_toolkit.cli.main import app
from gmail_toolkit.mbox_parser import iter_mbox

runner = CliRunner()

_MBOX = """From sender@example.com Mon Jul 21 10:00:00 2026
Message-ID: <a@example.com>
From: Fictional Sender <sender@example.com>
Date: Mon, 21 Jul 2026 10:00:00 -0400
Subject: With attachment
To: recipient@example.com
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="B"

--B
Content-Type: text/plain; charset="utf-8"

Hello plain.
--B
Content-Type: application/pdf; name="doc.pdf"
Content-Transfer-Encoding: base64
Content-Disposition: attachment; filename="doc.pdf"

JVBERi0xLjQK
--B--

From sender@example.com Mon Jul 21 10:01:00 2026
Message-ID: <b@example.com>
From: Fictional Sender <sender@example.com>
Date: Mon, 21 Jul 2026 10:01:00 -0400
Subject: Second
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

Second message.

From other@example.com Mon Jul 21 10:02:00 2026
From: Other Sender <other@example.com>
Date: Mon, 21 Jul 2026 10:02:00 -0400
Subject: No id
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

No Message-ID here.
"""


@pytest.fixture
def small_mbox(tmp_path: Path) -> Path:
    path = tmp_path / "small.mbox"
    path.write_text(_MBOX, encoding="utf-8")
    return path


def test_preview_shallow_matches_full_on_reported_values(
    tmp_path: Path, small_mbox: Path
) -> None:
    exports = tmp_path / "exports"
    shallow = mbox_module.preview_mbox(small_mbox, exports)
    full = mbox_module.preview_mbox(small_mbox, exports, full=True)
    assert shallow["shallow"] is True
    assert full["shallow"] is False
    for key in (
        "total",
        "errors",
        "with_message_id",
        "without_message_id",
        "with_date",
        "without_date",
        "with_attachments",
        "attachment_files",
        "attachment_bytes",
        "eml_files",
        "sender_count",
        "date_min",
        "date_max",
        "by_brand",
        "by_label",
        "top_senders",
    ):
        assert shallow[key] == full[key], key
    # Attachment bytes: base64 arithmetic (9) equals the decode (9).
    assert shallow["attachment_files"] == 1
    assert shallow["attachment_bytes"] == 9


def test_preview_shallow_leaves_no_id_message_unchecked(
    tmp_path: Path, small_mbox: Path
) -> None:
    exports = tmp_path / "exports"
    shallow = mbox_module.preview_mbox(small_mbox, exports)
    assert shallow["new"] == 2
    assert shallow["duplicates"] == 0
    assert shallow["unchecked"] == 1
    full = mbox_module.preview_mbox(small_mbox, exports, full=True)
    assert full["new"] == 3
    assert full["duplicates"] == 0
    assert full["unchecked"] == 0


def test_preview_shallow_after_import(tmp_path: Path, small_mbox: Path) -> None:
    exports = tmp_path / "exports"
    mbox_module.import_mbox(small_mbox, exports)
    shallow = mbox_module.preview_mbox(small_mbox, exports)
    assert shallow["new"] == 0
    assert shallow["duplicates"] == 2
    assert shallow["unchecked"] == 1
    full = mbox_module.preview_mbox(small_mbox, exports, full=True)
    assert full["new"] == 0
    assert full["duplicates"] == 3
    assert full["unchecked"] == 0


def test_preview_shallow_eml_bytes_is_file_size_estimate(
    tmp_path: Path, small_mbox: Path
) -> None:
    exports = tmp_path / "exports"
    shallow = mbox_module.preview_mbox(small_mbox, exports)
    assert shallow["eml_files"] == 3
    assert shallow["eml_bytes"] == small_mbox.stat().st_size
    assert shallow["eml_bytes_estimated"] is True
    full = mbox_module.preview_mbox(small_mbox, exports, full=True)
    assert full["eml_bytes_estimated"] is False
    # The exact total is the sum of the re-serialised messages: the
    # file-size estimate runs high by the "From " separator lines.
    exact = 0
    messages = iter_mbox(small_mbox)
    try:
        for msg in messages:
            exact += len(msg.as_bytes())
    finally:
        messages.close()
    assert full["eml_bytes"] == exact
    assert exact < small_mbox.stat().st_size


def test_preview_cli_shallow_default_and_full(
    tmp_path: Path, small_mbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        shallow = runner.invoke(
            app, ["mbox", "preview", str(small_mbox), "--exports-dir", "exports"]
        )
        assert shallow.exit_code == 0, shallow.output
        assert "2 new" in shallow.output
        assert "1 without Message-ID not checked" in shallow.output
        assert "(estimated from the .mbox file size)" in shallow.output
        assert "not dedupe-checked" in shallow.output
        full = runner.invoke(
            app,
            ["mbox", "preview", str(small_mbox), "--exports-dir", "exports", "--full"],
        )
        assert full.exit_code == 0, full.output
        assert "3 new" in full.output
        assert "not checked" not in full.output
        assert "(estimated" not in full.output
        assert "(fallback ids)" in full.output
