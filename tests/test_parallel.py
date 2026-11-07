"""Parallel import: the split, the driver, the merge, and resume."""

from __future__ import annotations

import json
import mailbox
import re
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gmail_toolkit import index_db, mbox_split
from gmail_toolkit.cli import mbox as mbox_module
from gmail_toolkit.cli.main import app
from gmail_toolkit.parallel_import import (
    chunk_exports_dir_for,
    chunks_dir_for,
    import_parallel,
)
from gmail_toolkit.process_email import read_report_frontmatter
from tests.test_mbox import _MBOX

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _write_mbox(tmp_path: Path, name: str = "test.mbox") -> Path:
    mbox_path = tmp_path / name
    mbox_path.write_text(_MBOX, encoding="utf-8")
    return mbox_path


def _message_ids(path: Path) -> list[str]:
    box = mailbox.mbox(path, create=False)
    # .keys() is required: iterating the box yields messages, not
    # keys — the same reason iter_mbox keeps it (see mbox_parser.py).
    ids = [str(box.get_message(key).get("Message-ID")) for key in box.keys()]  # noqa: SIM118
    box.close()
    return ids


def _report_files(exports: Path) -> dict[str, bytes]:
    return {
        path.relative_to(exports).as_posix(): path.read_bytes()
        for path in sorted(exports.rglob("*.md"))
    }


# --- Split ---


def test_split_even_chunks_no_loss_no_dup(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    chunks = mbox_split.split_mbox(mbox_path, 2, tmp_path / "chunks")
    assert len(chunks) == 2
    assert [_message_ids(c) for c in chunks] == [
        ["<msg1@example.com>", "<msg1@example.com>"],
        ["None", "<msg4@example.com>", "<msg5@example.com>"],
    ]
    for chunk in chunks:
        assert chunk.open("rb").read(5) == b"From "


def test_split_clamps_to_message_count(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    chunks = mbox_split.split_mbox(mbox_path, 9, tmp_path / "chunks")
    assert len(chunks) == 5


def test_split_rejects_no_separators(tmp_path: Path) -> None:
    bad = tmp_path / "bad.mbox"
    bad.write_text("no separators here\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not an .mbox"):
        mbox_split.split_mbox(bad, 2, tmp_path / "chunks")


def test_manifest_matches_and_stale(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    chunks_dir = tmp_path / "chunks"
    mbox_split.split_mbox(mbox_path, 2, chunks_dir)
    manifest = mbox_split.read_manifest(chunks_dir)
    assert mbox_split.manifest_matches(manifest, mbox_path, 2)
    assert not mbox_split.manifest_matches(manifest, mbox_path, 3)
    assert mbox_split.existing_chunks(chunks_dir, manifest) != []
    mbox_path.write_text(_MBOX + "\n", encoding="utf-8")
    assert not mbox_split.manifest_matches(manifest, mbox_path, 2)


# --- Driver end-to-end ---


def test_import_parallel_merges(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    exports = tmp_path / "exports"
    counts = import_parallel(mbox_path, exports, parts=2)
    assert counts["imported"] == 4
    assert counts["duplicates"] == 1
    assert counts["merged"] == 4
    subjects = sorted(
        str(read_report_frontmatter(p)["Subject"]) for p in exports.rglob("*.md")
    )
    assert subjects == [
        "No date note",
        "Security alert",
        "Security alert: meeting invite",
        "With attachment",
    ]
    # The chunks and per-chunk exports are gone after a success.
    assert not chunks_dir_for(mbox_path).exists()
    assert not chunk_exports_dir_for(exports).exists()
    # Reports record the original .mbox as their source, not a chunk.
    frontmatter = read_report_frontmatter(next(iter(exports.rglob("*.md"))))
    assert frontmatter["SourceFile"] == str(mbox_path)


def test_import_parallel_matches_single_import(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    single = tmp_path / "single"
    mbox_module.import_mbox(mbox_path, single)
    parallel = tmp_path / "parallel"
    counts = import_parallel(mbox_path, parallel, parts=2)
    assert counts["merged"] == 4
    assert _report_files(single) == _report_files(parallel)


def test_import_parallel_with_save_eml_and_log(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    exports = tmp_path / "exports"
    log_path = tmp_path / "import.jsonl"
    counts = import_parallel(
        mbox_path, exports, parts=2, save_eml=True, log_path=log_path
    )
    assert counts["eml_files"] == 4
    assert len(list(exports.rglob("*.eml"))) == 4
    records = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()
    ]
    assert len([r for r in records if r["event"] == "message"]) == 5
    summaries = [r for r in records if r["event"] == "summary"]
    assert len(summaries) == 3  # one per chunk, plus the combined one
    assert summaries[-1]["merged"] == 4
    assert not list(tmp_path.glob("import.part*.jsonl"))


def test_import_parallel_resume(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    chunks_dir = chunks_dir_for(mbox_path)
    chunks = mbox_split.split_mbox(mbox_path, 2, chunks_dir)
    # Interrupt chunk 1 after one message: a --limit run leaves a
    # checkpoint, exactly as an interrupted run would. The checkpoint
    # needs the chunk's key, as the CLI passes it for a loose file.
    chunk_exports = chunk_exports_dir_for(tmp_path / "exports")
    mbox_module.import_mbox(
        chunks[0],
        chunk_exports / "part1",
        limit=1,
        quiet=True,
        checkpoint_key=str(chunks[0].resolve()),
    )
    assert (chunk_exports / "part1").is_dir()
    counts = import_parallel(mbox_path, tmp_path / "exports", parts=2, resume=True)
    assert counts["resumed"] == 1
    assert counts["imported"] == 3
    assert counts["merged"] == 4


def test_import_parallel_index_builds_over_merged(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    exports = tmp_path / "exports"
    import_parallel(mbox_path, exports, parts=2)
    built = index_db.build_index(exports)
    assert built["messages"] == 4
    connection = sqlite3.connect(exports / "index.db")
    assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 4
    connection.close()


# --- CLI refusals and help ---


def test_parallel_flag_in_help() -> None:
    output = _strip_ansi(runner.invoke(app, ["mbox", "import", "--help"]).output)
    assert "--parallel" in output


def test_parallel_refuses_limit(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    result = runner.invoke(
        app, ["mbox", "import", str(mbox_path), "--parallel", "2", "--limit", "1"]
    )
    assert result.exit_code == 2
    assert "--parallel cannot be combined with --limit" in _strip_ansi(result.output)


def test_parallel_refuses_dry_run(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    result = runner.invoke(
        app, ["mbox", "import", str(mbox_path), "--parallel", "2", "--dry-run"]
    )
    assert result.exit_code == 2
    assert "--parallel cannot be combined with --dry-run" in _strip_ansi(result.output)


def test_parallel_refuses_one_worker(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    result = runner.invoke(app, ["mbox", "import", str(mbox_path), "--parallel", "1"])
    assert result.exit_code == 2
    assert "at least 2 workers" in _strip_ansi(result.output)


def test_parallel_refuses_directory_and_zip(tmp_path: Path) -> None:
    _write_mbox(tmp_path)
    result = runner.invoke(app, ["mbox", "import", str(tmp_path), "--parallel", "2"])
    assert result.exit_code == 2
    assert "single loose .mbox file" in _strip_ansi(result.output)
    zip_path = tmp_path / "takeout.zip"
    zip_path.write_bytes(b"PK\x03\x04")
    result = runner.invoke(app, ["mbox", "import", str(zip_path), "--parallel", "2"])
    assert result.exit_code == 2
    assert "single loose .mbox file" in _strip_ansi(result.output)


def test_parallel_cli_end_to_end(tmp_path: Path) -> None:
    mbox_path = _write_mbox(tmp_path)
    result = runner.invoke(
        app,
        [
            "mbox",
            "import",
            str(mbox_path),
            "--parallel",
            "2",
            "--exports-dir",
            str(tmp_path / "exports"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "4 imported" in result.output
    assert "Merged into" in result.output and "4 unique report(s)" in result.output
