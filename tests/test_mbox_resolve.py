"""mbox path resolution tests: directory scan + Takeout .zip support.

Synthetic .mbox files and .zip files, no Gmail API, no live data.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from gmail_toolkit.cli import mbox as mbox_module
from gmail_toolkit.cli.main import app
from gmail_toolkit.process_email import read_report_frontmatter

runner = CliRunner()

_ONE = """From sender@example.com Mon Jul 21 10:00:00 2026
Message-ID: <resolve1@example.com>
From: Fictional Sender <sender@example.com>
Date: Mon, 21 Jul 2026 10:00:00 -0400
Subject: Resolve test one
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

First message.
"""

_TWO = """From other@example.com Mon Jul 21 10:01:00 2026
Message-ID: <resolve2@example.com>
From: Other Sender <other@example.com>
Date: Mon, 21 Jul 2026 10:01:00 -0400
Subject: Resolve test two
To: recipient@example.com
Content-Type: text/plain; charset="utf-8"

Second message.
"""


def _write_mbox(path: Path, text: str = _ONE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_zip(path: Path, entries: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in entries.items():
            zf.writestr(name, text)
    return path


def test_collect_direct_mbox_file(tmp_path: Path) -> None:
    mbox = _write_mbox(tmp_path / "All Mail.mbox")
    candidates = mbox_module._collect_mbox_candidates(mbox)
    assert len(candidates) == 1
    assert candidates[0].display == str(mbox)
    assert candidates[0].path == mbox
    assert candidates[0].zip_path is None


def test_collect_directory_single_nested(tmp_path: Path) -> None:
    # Unzipped Takeout nests two levels down; a top-level scan must not miss it.
    mbox = _write_mbox(tmp_path / "Takeout" / "Mail" / "All Mail.mbox")
    candidates = mbox_module._collect_mbox_candidates(tmp_path)
    assert [c.display for c in candidates] == [str(mbox)]


def test_collect_directory_multiple_sorted(tmp_path: Path) -> None:
    first = _write_mbox(tmp_path / "b.mbox", _TWO)
    second = _write_mbox(tmp_path / "a.mbox", _ONE)
    candidates = mbox_module._collect_mbox_candidates(tmp_path)
    assert [c.display for c in candidates] == [str(second), str(first)]


def test_collect_directory_none(tmp_path: Path) -> None:
    assert mbox_module._collect_mbox_candidates(tmp_path) == []


def test_collect_zip_single(tmp_path: Path) -> None:
    zf = _write_zip(
        tmp_path / "takeout-20261031T230054Z-1-002.zip",
        {"Takeout/Mail/All Mail.mbox": _ONE},
    )
    candidates = mbox_module._collect_mbox_candidates(zf)
    assert len(candidates) == 1
    assert candidates[0].display == f"{zf}!Takeout/Mail/All Mail.mbox"
    assert candidates[0].path is None
    assert candidates[0].zip_path == zf
    assert candidates[0].entry == "Takeout/Mail/All Mail.mbox"


def test_collect_zip_multiple(tmp_path: Path) -> None:
    zf = _write_zip(
        tmp_path / "takeout.zip",
        {
            "Takeout/Mail/All Mail.mbox": _ONE,
            "Takeout/Mail/Label.mbox": _TWO,
        },
    )
    candidates = mbox_module._collect_mbox_candidates(zf)
    assert [c.entry for c in candidates] == [
        "Takeout/Mail/All Mail.mbox",
        "Takeout/Mail/Label.mbox",
    ]


def test_collect_zip_none(tmp_path: Path) -> None:
    zf = _write_zip(tmp_path / "takeout.zip", {"Takeout/Mail/notes.txt": "hi"})
    assert mbox_module._collect_mbox_candidates(zf) == []


def test_collect_zip_corrupt_direct(tmp_path: Path) -> None:
    bad = tmp_path / "takeout.zip"
    bad.write_bytes(b"not a zip at all")
    with pytest.raises(typer.Exit) as excinfo:
        mbox_module._collect_mbox_candidates(bad)
    assert excinfo.value.exit_code == 1


def test_collect_directory_mixed(tmp_path: Path) -> None:
    loose = _write_mbox(tmp_path / "loose.mbox")
    zf = _write_zip(tmp_path / "takeout.zip", {"Takeout/Mail/All Mail.mbox": _ONE})
    candidates = mbox_module._collect_mbox_candidates(tmp_path)
    assert [c.display for c in candidates] == [
        str(loose),
        f"{zf}!Takeout/Mail/All Mail.mbox",
    ]


def test_collect_directory_skips_corrupt_zip(tmp_path: Path) -> None:
    (tmp_path / "bad.zip").write_bytes(b"not a zip at all")
    mbox = _write_mbox(tmp_path / "good.mbox")
    candidates = mbox_module._collect_mbox_candidates(tmp_path)
    assert [c.display for c in candidates] == [str(mbox)]


def test_collect_wrong_suffix_file(tmp_path: Path) -> None:
    other = tmp_path / "notes.txt"
    other.write_text("hi", encoding="utf-8")
    with pytest.raises(typer.Exit) as excinfo:
        mbox_module._collect_mbox_candidates(other)
    assert excinfo.value.exit_code == 1


def test_choose_single_no_prompt(tmp_path: Path) -> None:
    mbox = _write_mbox(tmp_path / "only.mbox")
    candidates = mbox_module._collect_mbox_candidates(mbox)
    assert mbox_module._choose_mbox_candidate(candidates, mbox) == candidates[0]


def test_choose_none_errors(tmp_path: Path) -> None:
    with pytest.raises(typer.Exit) as excinfo:
        mbox_module._choose_mbox_candidate([], tmp_path)
    assert excinfo.value.exit_code == 1


def test_choose_multiple_non_tty_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_mbox(tmp_path / "a.mbox")
    _write_mbox(tmp_path / "b.mbox", _TWO)
    monkeypatch.setattr(mbox_module, "_stdin_is_tty", lambda: False)
    candidates = mbox_module._collect_mbox_candidates(tmp_path)
    with pytest.raises(typer.Exit) as excinfo:
        mbox_module._choose_mbox_candidate(candidates, tmp_path)
    assert excinfo.value.exit_code == 1


def test_preview_directory_multiple_non_tty(tmp_path: Path) -> None:
    _write_mbox(tmp_path / "a.mbox")
    _write_mbox(tmp_path / "b.mbox", _TWO)
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "preview", str(tmp_path), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 1
    assert "matches 2 .mbox files" in result.output
    assert "a.mbox" in result.output
    assert "b.mbox" in result.output


def test_preview_directory_multiple_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_mbox(tmp_path / "a.mbox")
    _write_mbox(tmp_path / "b.mbox", _TWO)
    monkeypatch.setattr(mbox_module, "_stdin_is_tty", lambda: True)
    exports = tmp_path / "exports"
    result = runner.invoke(
        app,
        ["mbox", "preview", str(tmp_path), "--exports-dir", str(exports)],
        input="2\n",
    )
    assert result.exit_code == 0, result.output
    assert f"Preview: {tmp_path / 'b.mbox'}" in result.output


def test_preview_directory_prompt_reprompts_on_bad_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_mbox(tmp_path / "a.mbox")
    _write_mbox(tmp_path / "b.mbox", _TWO)
    monkeypatch.setattr(mbox_module, "_stdin_is_tty", lambda: True)
    exports = tmp_path / "exports"
    result = runner.invoke(
        app,
        ["mbox", "preview", str(tmp_path), "--exports-dir", str(exports)],
        input="9\nnot-a-number\n1\n",
    )
    assert result.exit_code == 0, result.output
    assert "Enter a number from 1 to 2." in result.output
    assert f"Preview: {tmp_path / 'a.mbox'}" in result.output


def test_resolve_zip_extracts_and_cleans_up(tmp_path: Path) -> None:
    zf = _write_zip(tmp_path / "takeout.zip", {"Takeout/Mail/All Mail.mbox": _ONE})
    with mbox_module._resolve_mbox_path(zf) as resolved:
        assert resolved.source == f"{zf}!Takeout/Mail/All Mail.mbox"
        assert resolved.path.read_text(encoding="utf-8") == _ONE
        extracted = resolved.path
    assert not extracted.exists()


def test_preview_from_zip(tmp_path: Path) -> None:
    zf = _write_zip(tmp_path / "takeout.zip", {"Takeout/Mail/All Mail.mbox": _ONE})
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "preview", str(zf), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert f"Preview: {zf}!Takeout/Mail/All Mail.mbox" in result.output
    assert "Messages: 1 (0 error(s) skipped)" in result.output


def test_preview_from_directory(tmp_path: Path) -> None:
    mbox = _write_mbox(tmp_path / "Takeout" / "Mail" / "All Mail.mbox")
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "preview", str(tmp_path), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert f"Preview: {mbox}" in result.output


def test_import_from_zip_records_zip_source(tmp_path: Path) -> None:
    zf = _write_zip(tmp_path / "takeout.zip", {"Takeout/Mail/All Mail.mbox": _ONE})
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "import", str(zf), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    reports = list(exports.rglob("*.md"))
    assert len(reports) == 1
    frontmatter = read_report_frontmatter(reports[0])
    assert frontmatter["SourceFile"] == f"{zf}!Takeout/Mail/All Mail.mbox"


def test_import_from_directory(tmp_path: Path) -> None:
    _write_mbox(tmp_path / "Takeout" / "Mail" / "All Mail.mbox")
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "import", str(tmp_path), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert len(list(exports.rglob("*.md"))) == 1


def test_verify_from_directory(tmp_path: Path) -> None:
    _write_mbox(tmp_path / "Takeout" / "Mail" / "All Mail.mbox")
    exports = tmp_path / "exports"
    imported = runner.invoke(
        app, ["mbox", "import", str(tmp_path), "--exports-dir", str(exports)]
    )
    assert imported.exit_code == 0, imported.output
    result = runner.invoke(
        app, ["mbox", "verify", str(tmp_path), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert "Verified present: 1" in result.output


def test_directory_no_candidates_errors(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    result = runner.invoke(
        app, ["mbox", "preview", str(tmp_path), "--exports-dir", str(exports)]
    )
    assert result.exit_code == 1
    assert "no .mbox file found" in result.output
