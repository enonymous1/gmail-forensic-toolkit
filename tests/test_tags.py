"""Non-destructive tags: the sidecar database, the tags CLI, and
``index search --tag`` — including the property the sidecar exists
for: an index rebuild never wipes a tag."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gmail_toolkit import annotations, index_db
from gmail_toolkit.cli import mbox as mbox_module
from gmail_toolkit.cli.main import app
from gmail_toolkit.process_email import read_report_frontmatter
from tests.test_mbox import _MBOX

runner = CliRunner()


@pytest.fixture
def reports(tmp_path: Path) -> tuple[Path, list[str]]:
    """Two real reports (from the shared 5-message fixture) and their
    paths relative to exports/."""
    exports = tmp_path / "exports"
    mbox_path = tmp_path / "test.mbox"
    mbox_path.write_text(_MBOX, encoding="utf-8")
    counts = mbox_module.import_mbox(mbox_path, exports)
    assert counts["imported"] == 4
    rels = sorted(
        str(path.relative_to(exports).as_posix()) for path in exports.rglob("*.md")
    )
    assert len(rels) == 4
    return exports, rels


def _subject(exports: Path, rel: str) -> str:
    return str(read_report_frontmatter(exports / rel)["Subject"])


# --- Sidecar: CRUD ---


def test_add_remove_list_case_insensitive(tmp_path: Path) -> None:
    db = tmp_path / "tags.db"
    assert annotations.add_tag(db, "a/b.md", "Relevant") is True
    assert annotations.add_tag(db, "a/b.md", "relevant") is False
    assert annotations.add_tag(db, "a/b.md", "Follow-up") is True
    assert annotations.add_tag(db, "c/d.md", "Relevant") is True
    assert annotations.tags_for_report(db, "a/b.md") == [
        "Follow-up",
        "Relevant",
    ]
    assert annotations.list_tags(db) == [("Relevant", 2), ("Follow-up", 1)]
    assert annotations.reports_for_tag(db, "RELEVANT") == ["a/b.md", "c/d.md"]
    assert annotations.remove_tag(db, "a/b.md", "RELEVANT") is True
    assert annotations.remove_tag(db, "a/b.md", "Relevant") is False
    assert annotations.tags_for_report(db, "a/b.md") == ["Follow-up"]
    assert annotations.list_tags(db) == [("Follow-up", 1), ("Relevant", 1)]


def test_empty_tag_rejected(tmp_path: Path) -> None:
    db = tmp_path / "tags.db"
    with pytest.raises(ValueError):
        annotations.add_tag(db, "a/b.md", "   ")
    with pytest.raises(ValueError):
        annotations.reports_for_tag(db, "")


def test_reads_on_missing_db_are_empty(tmp_path: Path) -> None:
    db = tmp_path / "tags.db"
    assert annotations.tags_for_report(db, "a/b.md") == []
    assert annotations.list_tags(db) == []
    assert annotations.reports_for_tag(db, "Relevant") == []


def test_sidecar_schema_version(tmp_path: Path) -> None:
    db = tmp_path / "tags.db"
    annotations.add_tag(db, "a/b.md", "Relevant")
    connection = sqlite3.connect(db)
    version = connection.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert version == "1"
    created = connection.execute("SELECT created_at FROM annotations").fetchone()[0]
    assert created  # an ISO timestamp is recorded, even if not printed
    connection.close()


# --- CLI: tags add/remove/list/show ---


def test_tags_cli_add_show_list_remove(reports: tuple[Path, list[str]]) -> None:
    exports, rels = reports
    first, second = rels[0], rels[1]
    added = runner.invoke(
        app, ["tags", "add", first, "Relevant", "--exports-dir", str(exports)]
    )
    assert added.exit_code == 0, added.output
    assert f"Tagged {first} as Relevant." in added.output
    again = runner.invoke(
        app, ["tags", "add", first, "Relevant", "--exports-dir", str(exports)]
    )
    assert again.exit_code == 0, again.output
    assert "already tagged" in again.output
    shown = runner.invoke(app, ["tags", "show", first, "--exports-dir", str(exports)])
    assert shown.exit_code == 0, shown.output
    assert shown.output.strip() == "Relevant"
    runner.invoke(
        app, ["tags", "add", second, "Relevant", "--exports-dir", str(exports)]
    )
    runner.invoke(
        app, ["tags", "add", second, "Follow-up", "--exports-dir", str(exports)]
    )
    listed = runner.invoke(app, ["tags", "list", "--exports-dir", str(exports)])
    assert listed.exit_code == 0, listed.output
    assert listed.output == "Relevant: 2\nFollow-up: 1\n"
    by_tag = runner.invoke(
        app,
        ["tags", "list", "--tag", "relevant", "--exports-dir", str(exports)],
    )
    assert by_tag.exit_code == 0, by_tag.output
    assert by_tag.output == f"{first}\n{second}\n"
    removed = runner.invoke(
        app, ["tags", "remove", first, "Relevant", "--exports-dir", str(exports)]
    )
    assert removed.exit_code == 0, removed.output
    assert f"Removed tag Relevant from {first}." in removed.output
    gone = runner.invoke(
        app, ["tags", "remove", first, "Relevant", "--exports-dir", str(exports)]
    )
    assert gone.exit_code == 0, gone.output
    assert "is not tagged" in gone.output
    empty = runner.invoke(app, ["tags", "show", first, "--exports-dir", str(exports)])
    assert empty.output.strip() == f"{first} has no tags."


def test_tags_cli_rejects_unknown_report_and_empty_tag(
    reports: tuple[Path, list[str]],
) -> None:
    exports, rels = reports
    missing = runner.invoke(
        app,
        ["tags", "add", "Example/nope.md", "Relevant", "--exports-dir", str(exports)],
    )
    assert missing.exit_code == 1
    assert "no such report" in missing.output.lower()
    empty = runner.invoke(
        app, ["tags", "add", rels[0], "   ", "--exports-dir", str(exports)]
    )
    assert empty.exit_code == 1
    assert "must not be empty" in empty.output


def test_tags_cli_no_tags_yet(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    listed = runner.invoke(app, ["tags", "list", "--exports-dir", str(exports)])
    assert listed.exit_code == 0, listed.output
    assert listed.output.strip() == "No tags yet."
    by_tag = runner.invoke(
        app, ["tags", "list", "--tag", "Relevant", "--exports-dir", str(exports)]
    )
    assert by_tag.output.strip() == "No reports tagged Relevant."


def test_tags_commands_in_help() -> None:
    output = runner.invoke(app, ["tags", "--help"]).output
    for command in ("add", "remove", "list", "show"):
        assert command in output


# --- Index search --tag, and the rebuild guarantee ---


def test_index_search_by_tag(reports: tuple[Path, list[str]]) -> None:
    exports, rels = reports
    index_db.build_index(exports)
    db = exports / "index.db"
    # No tags database yet: a tag search matches nothing and creates
    # no sidecar file.
    assert index_db.search_index(db, "", tag="Relevant") == []
    assert not (exports / "tags.db").exists()
    first, second = rels[0], rels[1]
    annotations.add_tag(exports / "tags.db", first, "Relevant")
    annotations.add_tag(exports / "tags.db", second, "Follow-up")
    by_tag = index_db.search_index(db, "", tag="relevant")
    assert [_subject(exports, r["report_path"]) for r in by_tag] == [
        _subject(exports, first)
    ]
    combined = index_db.search_index(db, _subject(exports, second), tag="Follow-up")
    assert [r["report_path"] for r in combined] == [second]
    assert index_db.search_index(db, "", tag="Privileged") == []
    assert index_db.search_index(db, "", tag="   ") == []


def test_index_search_by_tag_cli(reports: tuple[Path, list[str]]) -> None:
    exports, rels = reports
    index_db.build_index(exports)
    first = rels[0]
    annotations.add_tag(exports / "tags.db", first, "Relevant")
    result = runner.invoke(
        app,
        ["index", "search", "--exports-dir", str(exports), "--tag", "Relevant"],
    )
    assert result.exit_code == 0, result.output
    assert _subject(exports, first) in result.output
    assert _subject(exports, rels[1]) not in result.output


def test_rebuild_and_delete_preserve_tags(
    reports: tuple[Path, list[str]],
) -> None:
    exports, rels = reports
    index_db.build_index(exports)
    first = rels[0]
    annotations.add_tag(exports / "tags.db", first, "Relevant")
    # A full rebuild and an incremental update must not touch the sidecar.
    index_db.build_index(exports)
    index_db.update_index(exports)
    assert annotations.tags_for_report(exports / "tags.db", first) == ["Relevant"]
    assert [
        r["report_path"]
        for r in index_db.search_index(exports / "index.db", "", tag="Relevant")
    ] == [first]
    # Deleting the index loses nothing the investigator added.
    (exports / "index.db").unlink()
    assert (exports / "tags.db").is_file()
    assert annotations.tags_for_report(exports / "tags.db", first) == ["Relevant"]
