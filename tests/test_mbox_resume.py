"""Checkpoint resume for mbox import: an interrupted run continues
from where it stopped instead of re-reading the whole file."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gmail_toolkit.cli import mbox as mbox_module
from gmail_toolkit.cli.main import app

runner = CliRunner()

_MBOX = """From sender@example.com Mon Jul 21 10:00:00 2026
Message-ID: <r0@example.com>
From: Fictional Sender <sender@example.com>
Date: Mon, 21 Jul 2026 10:00:00 -0400
Subject: Resume zero
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

Zero.

From sender@example.com Mon Jul 21 10:01:00 2026
Message-ID: <r1@example.com>
From: Fictional Sender <sender@example.com>
Date: Mon, 21 Jul 2026 10:01:00 -0400
Subject: Resume one
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

One.

From other@example.com Mon Jul 21 10:02:00 2026
Message-ID: <r2@example.com>
From: Other Sender <other@example.com>
Date: Mon, 21 Jul 2026 10:02:00 -0400
Subject: Resume two
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

Two.

From other@example.com Mon Jul 21 10:03:00 2026
Message-ID: <r3@example.com>
From: Other Sender <other@example.com>
Date: Mon, 21 Jul 2026 10:03:00 -0400
Subject: Resume three
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

Three.

From sender@example.com Mon Jul 21 10:04:00 2026
Message-ID: <r4@example.com>
From: Fictional Sender <sender@example.com>
Date: Mon, 21 Jul 2026 10:04:00 -0400
Subject: Resume four
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

Four.
"""


@pytest.fixture
def resume_mbox(tmp_path: Path) -> Path:
    path = tmp_path / "resume.mbox"
    path.write_text(_MBOX, encoding="utf-8")
    return path


def _key(mbox_file: Path) -> str:
    return str(mbox_file.resolve())


def _checkpoints(exports: Path) -> list[Path]:
    return sorted(exports.glob("import-checkpoint-*.json"))


def test_import_limit_leaves_checkpoint(tmp_path: Path, resume_mbox: Path) -> None:
    exports = tmp_path / "exports"
    counts = mbox_module.import_mbox(
        resume_mbox, exports, limit=2, checkpoint_key=_key(resume_mbox)
    )
    assert counts["imported"] == 2
    assert counts["total"] == 2
    assert counts["resumed"] == 0
    found = _checkpoints(exports)
    assert len(found) == 1
    data = json.loads(found[0].read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["source"] == _key(resume_mbox)
    assert data["size"] == resume_mbox.stat().st_size
    assert data["mtime"] == resume_mbox.stat().st_mtime
    assert data["next_index"] == 2


def test_resume_completes_import_and_deletes_checkpoint(
    tmp_path: Path, resume_mbox: Path
) -> None:
    exports = tmp_path / "exports"
    mbox_module.import_mbox(
        resume_mbox, exports, limit=2, checkpoint_key=_key(resume_mbox)
    )
    counts = mbox_module.import_mbox(
        resume_mbox, exports, resume=True, checkpoint_key=_key(resume_mbox)
    )
    assert counts["resumed"] == 2
    assert counts["total"] == 3
    assert counts["imported"] == 3
    assert counts["duplicates"] == 0
    assert len(list(exports.rglob("*.md"))) == 5
    assert _checkpoints(exports) == []


def test_resume_no_checkpoint_starts_fresh(tmp_path: Path, resume_mbox: Path) -> None:
    exports = tmp_path / "exports"
    counts = mbox_module.import_mbox(
        resume_mbox, exports, resume=True, checkpoint_key=_key(resume_mbox)
    )
    assert counts["resumed"] == 0
    assert counts["total"] == 5
    assert counts["imported"] == 5


def test_resume_stale_checkpoint_starts_fresh(
    tmp_path: Path, resume_mbox: Path
) -> None:
    exports = tmp_path / "exports"
    mbox_module.import_mbox(
        resume_mbox, exports, limit=2, checkpoint_key=_key(resume_mbox)
    )
    # The file changed after the checkpoint: its offsets are untrusted.
    with resume_mbox.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    counts = mbox_module.import_mbox(
        resume_mbox, exports, resume=True, checkpoint_key=_key(resume_mbox)
    )
    assert counts["resumed"] == 0
    assert counts["total"] == 5
    assert counts["imported"] == 3
    assert counts["duplicates"] == 2


def test_resume_corrupt_checkpoint_starts_fresh(
    tmp_path: Path, resume_mbox: Path
) -> None:
    exports = tmp_path / "exports"
    mbox_module.import_mbox(
        resume_mbox, exports, limit=2, checkpoint_key=_key(resume_mbox)
    )
    found = _checkpoints(exports)
    assert len(found) == 1
    found[0].write_text("not json", encoding="utf-8")
    counts = mbox_module.import_mbox(
        resume_mbox, exports, resume=True, checkpoint_key=_key(resume_mbox)
    )
    assert counts["resumed"] == 0
    assert counts["total"] == 5


def test_resume_does_not_recreate_deleted_report(
    tmp_path: Path, resume_mbox: Path
) -> None:
    exports = tmp_path / "exports"
    mbox_module.import_mbox(
        resume_mbox, exports, limit=2, checkpoint_key=_key(resume_mbox)
    )
    reports = sorted(exports.rglob("*.md"))
    assert len(reports) == 2
    deleted = reports[0]
    deleted.unlink()
    mbox_module.import_mbox(
        resume_mbox, exports, resume=True, checkpoint_key=_key(resume_mbox)
    )
    # The deleted report is past the checkpoint, so resume skips it;
    # only a full re-run (no --resume) would rebuild it.
    assert not deleted.exists()
    assert len(list(exports.rglob("*.md"))) == 4


def test_resume_journal_uses_global_indices(tmp_path: Path, resume_mbox: Path) -> None:
    exports = tmp_path / "exports"
    log = tmp_path / "import.jsonl"
    mbox_module.import_mbox(
        resume_mbox,
        exports,
        limit=2,
        log_path=log,
        checkpoint_key=_key(resume_mbox),
    )
    mbox_module.import_mbox(
        resume_mbox,
        exports,
        log_path=log,
        resume=True,
        checkpoint_key=_key(resume_mbox),
    )
    records = [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["event"] == "message"
    ]
    assert [r["index"] for r in records] == [0, 1, 2, 3, 4]


def test_dry_run_writes_no_checkpoint(tmp_path: Path, resume_mbox: Path) -> None:
    exports = tmp_path / "exports"
    mbox_module.import_mbox(
        resume_mbox, exports, dry_run=True, checkpoint_key=_key(resume_mbox)
    )
    assert _checkpoints(exports) == []
    assert not exports.exists()


def test_import_cli_resume_conflicts(
    tmp_path: Path, resume_mbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        dry = runner.invoke(
            app,
            ["mbox", "import", str(resume_mbox), "--resume", "--dry-run"],
        )
        assert dry.exit_code != 0
        assert "cannot be combined" in dry.output
        limited = runner.invoke(
            app, ["mbox", "import", str(resume_mbox), "--resume", "--limit", "2"]
        )
        assert limited.exit_code != 0
        assert "cannot be combined" in limited.output


def test_import_cli_resume_zip_refused(tmp_path: Path) -> None:
    zip_path = tmp_path / "takeout.zip"
    mbox_path = tmp_path / "takeout.mbox"
    mbox_path.write_text(_MBOX, encoding="utf-8")
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.write(mbox_path, "Takeout/Mail/All Mail.mbox")
    result = runner.invoke(
        app, ["mbox", "import", str(zip_path), "--resume"], input="1\n"
    )
    assert result.exit_code != 0
    assert "cannot resume" in result.output


def test_import_cli_resume_flow(
    tmp_path: Path, resume_mbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        first = runner.invoke(
            app,
            [
                "mbox",
                "import",
                str(resume_mbox),
                "--exports-dir",
                "exports",
                "--limit",
                "2",
            ],
        )
        assert first.exit_code == 0, first.output
        missing = runner.invoke(
            app,
            [
                "mbox",
                "import",
                str(resume_mbox),
                "--exports-dir",
                "exports",
                "--resume",
            ],
        )
        assert missing.exit_code == 0, missing.output
        assert "Resuming from checkpoint" in missing.output
        assert "Resumed from checkpoint: 2 message(s)" in missing.output
        assert "3 imported" in missing.output
        assert not list((tmp_path / "exports").glob("import-checkpoint-*.json"))


def test_import_cli_resume_no_checkpoint(
    tmp_path: Path, resume_mbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            [
                "mbox",
                "import",
                str(resume_mbox),
                "--exports-dir",
                "exports",
                "--resume",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "No checkpoint found" in result.output
        assert "5 imported" in result.output
