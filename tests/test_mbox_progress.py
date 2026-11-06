"""mbox progress tests: status lines during long preview/import/verify runs.

Synthetic .mbox files and .zip files, no Gmail API, no live data.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

from typer.testing import CliRunner

from gmail_toolkit.cli import mbox as mbox_module
from gmail_toolkit.cli.main import app

runner = CliRunner()


def _big_mbox(count: int) -> str:
    parts = []
    for i in range(count):
        parts.append(
            f"""From sender{i}@example.com Mon Jul 21 10:00:00 2026
Message-ID: <prog{i}@example.com>
From: Sender {i} <sender{i}@example.com>
Date: Mon, 21 Jul 2026 10:00:00 -0400
Subject: Progress {i}
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

Body {i}.

"""
        )
    return "".join(parts)


def test_format_size() -> None:
    assert mbox_module._format_size(0) == "0 bytes"
    assert mbox_module._format_size(505) == "505 bytes"
    assert mbox_module._format_size(1536) == "1.5 KB"
    assert mbox_module._format_size(2 * 1024 * 1024) == "2.0 MB"
    assert mbox_module._format_size(5 * 1024**3) == "5.0 GB"


def test_preview_reports_progress_every_1000(tmp_path: Path) -> None:
    mbox = tmp_path / "big.mbox"
    mbox.write_text(_big_mbox(2500), encoding="utf-8")
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "preview", str(mbox), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert "Scanning" in result.output
    assert "1,000 messages scanned" in result.output
    assert "2,000 messages scanned" in result.output
    assert "Messages: 2500 (0 error(s) skipped)" in result.output


def test_preview_no_progress_under_1000(tmp_path: Path) -> None:
    mbox = tmp_path / "small.mbox"
    mbox.write_text(_big_mbox(10), encoding="utf-8")
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "preview", str(mbox), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert "messages scanned" not in result.output
    assert "Scanning" in result.output


def test_preview_from_zip_reports_extraction(tmp_path: Path) -> None:
    mbox = tmp_path / "big.mbox"
    mbox.write_text(_big_mbox(2500), encoding="utf-8")
    zf = tmp_path / "takeout.zip"
    with zipfile.ZipFile(zf, "w") as archive:
        archive.write(mbox, "Takeout/Mail/All Mail.mbox")
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "preview", str(zf), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert "Extracting Takeout/Mail/All Mail.mbox from" in result.output
    assert "1,000 messages scanned" in result.output
    assert "2,000 messages scanned" in result.output
    assert "Messages: 2500 (0 error(s) skipped)" in result.output


def test_import_progress_and_quiet(tmp_path: Path) -> None:
    mbox = tmp_path / "big.mbox"
    mbox.write_text(_big_mbox(1500), encoding="utf-8")
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "import", str(mbox), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert "Importing" in result.output
    assert "1,000 messages scanned" in result.output

    quiet_exports = tmp_path / "exports-quiet"
    quiet = runner.invoke(
        app,
        [
            "mbox",
            "import",
            str(mbox),
            "--exports-dir",
            str(quiet_exports),
            "--quiet",
        ],
    )
    assert quiet.exit_code == 0, quiet.output
    assert "messages scanned" not in quiet.output
    assert "1500 imported" in quiet.output


def test_verify_reports_progress(tmp_path: Path) -> None:
    mbox = tmp_path / "big.mbox"
    mbox.write_text(_big_mbox(1500), encoding="utf-8")
    exports = tmp_path / "exports"
    imported = runner.invoke(
        app, ["mbox", "import", str(mbox), "--exports-dir", str(exports)]
    )
    assert imported.exit_code == 0, imported.output
    result = runner.invoke(
        app, ["mbox", "verify", str(mbox), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert "Verifying" in result.output
    assert "1,000 messages scanned" in result.output
    assert "Verified present: 1500" in result.output
