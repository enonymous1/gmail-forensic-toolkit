"""Derived-root layout tests: new write defaults, compat reads, migrate.

Every fixture is invented — no real user data in the test tree.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from typer.testing import CliRunner

import gmail_toolkit.index_db as index_db
import gmail_toolkit.labels_merge as merge
from gmail_toolkit.cli.main import app
from gmail_toolkit.exports_migrate import (
    apply_migrate_plan,
    build_migrate_plan,
    write_migrate_plan_csv,
)
from gmail_toolkit.paths import (
    default_derived_dir,
    resolve_derived_dir,
)
from gmail_toolkit.viewer import _read_labels
from tests.conftest import FakeService
from tests.test_labels_calendar import _LABELS, _label_service

runner = CliRunner()

_LABELS_JSON = [
    {"id": "INBOX", "name": "INBOX", "type": "system", "messagesTotal": 3},
    {"id": "L-1", "name": "Fictional", "type": "user", "messagesTotal": 1},
]


def test_default_derived_dir() -> None:
    assert default_derived_dir(Path("exports")) == Path("derived")
    assert default_derived_dir(Path("/work/exports")) == Path("/work/derived")
    assert default_derived_dir(Path("/work/proj/data")) == Path("/work/proj/derived")
    assert resolve_derived_dir(Path("exports"), None) == Path("derived")
    assert resolve_derived_dir(Path("exports"), Path("custom")) == Path("custom")


def _write_inventory(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_LABELS_JSON), encoding="utf-8")


def test_viewer_read_labels_derived_first(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    _write_inventory(root / "labels" / "labels.json")
    _write_inventory(default_derived_dir(root) / "labels" / "labels.json")
    # The derived copy wins; make it distinguishable.
    derived = default_derived_dir(root) / "labels" / "labels.json"
    derived.write_text(
        json.dumps([{"id": "X", "name": "Derived Only", "type": "user"}]),
        encoding="utf-8",
    )
    rows, warning = _read_labels(root)
    assert [row["name"] for row in rows] == ["Derived Only"]
    assert warning is None


def test_viewer_read_labels_old_fallback_warns(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    _write_inventory(root / "labels" / "labels.json")
    rows, warning = _read_labels(root)
    assert [row["name"] for row in rows] == ["INBOX", "Fictional"]
    assert warning is not None
    assert "old location" in warning
    assert "exports migrate" in warning


def test_viewer_read_labels_neither_is_empty(tmp_path: Path) -> None:
    rows, warning = _read_labels(tmp_path / "exports")
    assert rows == []
    assert warning is None


def test_index_read_labels_derived_first_and_fallback(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    _write_inventory(root / "labels" / "labels.json")
    assert [row["name"] for row in index_db._read_labels(root)] == [
        "INBOX",
        "Fictional",
    ]
    derived = default_derived_dir(root) / "labels" / "labels.json"
    derived.parent.mkdir(parents=True, exist_ok=True)
    derived.write_text(
        json.dumps([{"id": "Y", "name": "Derived Only", "type": "user"}]),
        encoding="utf-8",
    )
    assert [row["name"] for row in index_db._read_labels(root)] == ["Derived Only"]


def test_labels_inventory_writes_derived_default(monkeypatch, tmp_path) -> None:
    import gmail_toolkit.cli.labels as labels_module

    monkeypatch.setattr(labels_module, "get_gmail_service", lambda: _label_service())
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "inventory"])
    assert result.exit_code == 0, result.output
    saved = json.loads(
        (tmp_path / "derived" / "labels" / "labels.json").read_text(encoding="utf-8")
    )
    assert saved == _LABELS
    assert not (tmp_path / "exports").exists()


def test_labels_inventory_explicit_output_still_wins(monkeypatch, tmp_path) -> None:
    import gmail_toolkit.cli.labels as labels_module

    monkeypatch.setattr(labels_module, "get_gmail_service", lambda: _label_service())
    out = tmp_path / "custom" / "labels.json"
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "inventory", "--output", str(out)])
    assert result.exit_code == 0, result.output
    assert out.is_file()
    assert not (tmp_path / "derived").exists()


def test_labels_details_writes_derived_default(monkeypatch, tmp_path) -> None:
    import gmail_toolkit.cli.labels as labels_module

    monkeypatch.setattr(labels_module, "get_gmail_service", lambda: _label_service())
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "details"])
    assert result.exit_code == 0, result.output
    details_dir = tmp_path / "derived" / "labels" / "details"
    assert (details_dir / "joined_label_details.json").is_file()
    assert not (tmp_path / "exports").exists()


def test_merge_details_prefers_derived_then_old(monkeypatch, tmp_path) -> None:
    service = FakeService(
        labels=[
            {"id": "L-1", "name": "Solo", "type": "user"},
        ],
        label_details={},
    )
    old = tmp_path / "exports" / "labels" / "details" / "joined_label_details.json"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text(json.dumps([{"id": "L-1", "messagesTotal": 0}]), encoding="utf-8")
    new = tmp_path / "derived" / "labels" / "details" / "joined_label_details.json"
    new.parent.mkdir(parents=True, exist_ok=True)
    new.write_text(json.dumps([{"id": "L-1", "messagesTotal": 4}]), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        plan = merge.build_merge_plan(service)
    assert plan.counts_source == f"details file {merge.DEFAULT_DETAILS_PATH}"
    assert plan.empty_deletes == []  # count 4, not empty
    new.unlink()
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        plan = merge.build_merge_plan(service)
    assert plan.counts_source == f"details file {merge.LEGACY_DETAILS_PATH}"
    assert len(plan.empty_deletes) == 1  # count 0 from the old file


def _migrate_tree(tmp_path: Path) -> Path:
    """A small exports tree: labels + deals to move, archive to keep."""
    exports = tmp_path / "exports"
    (exports / "labels" / "details").mkdir(parents=True)
    (exports / "labels" / "labels.json").write_text(
        '[{"id": "INBOX"}]', encoding="utf-8"
    )
    (exports / "labels" / "details" / "joined_label_details.json").write_text(
        "[]", encoding="utf-8"
    )
    (exports / "labels" / "snapshots" / "2026-11-13-120000").mkdir(parents=True)
    (exports / "labels" / "snapshots" / "2026-11-13-120000" / "labels.json").write_text(
        "[]", encoding="utf-8"
    )
    (exports / "deals").mkdir(parents=True)
    (exports / "deals" / "slickdeals-deals-2026-11-13-120000.csv").write_text(
        "store,title\n", encoding="utf-8"
    )
    (exports / "deals" / "slickdeals-deals-2026-11-13-120000.json").write_text(
        "[]", encoding="utf-8"
    )
    # Archive content that must never move.
    (exports / "Example").mkdir(parents=True)
    (exports / "Example" / "report.md").write_text("# report\n", encoding="utf-8")
    (exports / "index.db").write_bytes(b"fake-index")
    (exports / "tags.db").write_bytes(b"fake-tags")
    return exports


def test_migrate_plan_lists_everything(tmp_path: Path) -> None:
    exports = _migrate_tree(tmp_path)
    plan = build_migrate_plan(exports)
    assert plan.derived_dir == tmp_path / "derived"
    assert len(plan.moves) == 5
    assert plan.total_bytes > 0
    assert plan.collisions == []
    assert plan.absent_dirs == []
    assert plan.empty_dirs == []
    sources = {item.source.relative_to(exports).as_posix() for item in plan.moves}
    assert sources == {
        "labels/labels.json",
        "labels/details/joined_label_details.json",
        "labels/snapshots/2026-11-13-120000/labels.json",
        "deals/slickdeals-deals-2026-11-13-120000.csv",
        "deals/slickdeals-deals-2026-11-13-120000.json",
    }
    destinations = {
        item.destination.relative_to(tmp_path / "derived").as_posix()
        for item in plan.moves
    }
    assert destinations == sources


def test_migrate_apply_moves_and_removes_old_dirs(tmp_path: Path) -> None:
    exports = _migrate_tree(tmp_path)
    plan = build_migrate_plan(exports)
    result = apply_migrate_plan(plan)
    assert result.moved == 5
    assert result.moved_bytes == plan.total_bytes
    assert result.failed == []
    assert result.remaining == []
    assert not (exports / "labels").exists()
    assert not (exports / "deals").exists()
    derived = tmp_path / "derived"
    assert (derived / "labels" / "labels.json").read_text(encoding="utf-8") == (
        '[{"id": "INBOX"}]'
    )
    assert (derived / "deals" / "slickdeals-deals-2026-11-13-120000.csv").exists()
    # Archive content stays put.
    assert (exports / "Example" / "report.md").is_file()
    assert (exports / "index.db").read_bytes() == b"fake-index"
    assert (exports / "tags.db").read_bytes() == b"fake-tags"


def test_migrate_plan_output_csv(tmp_path: Path) -> None:
    exports = _migrate_tree(tmp_path)
    plan = build_migrate_plan(exports)
    out = tmp_path / "migrate-plan.csv"
    written = write_migrate_plan_csv(plan, out)
    rows = list(csv.DictReader(written.open(newline="", encoding="utf-8")))
    assert len(rows) == 5
    assert {row["operation"] for row in rows} == {"move"}
    assert all(int(row["bytes"]) > 0 for row in rows)


def test_migrate_collision_never_overwrites(tmp_path: Path) -> None:
    exports = _migrate_tree(tmp_path)
    derived = tmp_path / "derived"
    clash = derived / "labels" / "labels.json"
    clash.parent.mkdir(parents=True)
    clash.write_text("PRE-EXISTING", encoding="utf-8")
    plan = build_migrate_plan(exports)
    assert len(plan.moves) == 4
    assert len(plan.collisions) == 1
    assert plan.collisions[0].source == exports / "labels" / "labels.json"
    result = apply_migrate_plan(plan)
    assert result.moved == 4
    assert result.skipped_collisions == 1
    assert clash.read_text(encoding="utf-8") == "PRE-EXISTING"
    assert (exports / "labels" / "labels.json").read_text(
        encoding="utf-8"
    ) == '[{"id": "INBOX"}]'
    # The old labels/ dir stays: it still holds the skipped file.
    assert (exports / "labels").is_dir()
    assert not (exports / "deals").exists()


def test_migrate_already_migrated_noop(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "Example").mkdir()
    plan = build_migrate_plan(exports)
    assert plan.is_empty
    result = runner.invoke(app, ["exports", "migrate", "--exports-dir", str(exports)])
    assert result.exit_code == 0, result.output
    assert "nothing to move" in result.output


def test_migrate_partial_state_only_deals(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    (exports / "deals").mkdir(parents=True)
    (exports / "deals" / "a.csv").write_text("x", encoding="utf-8")
    plan = build_migrate_plan(exports)
    assert plan.absent_dirs == ["labels"]
    assert len(plan.moves) == 1
    result = apply_migrate_plan(plan)
    assert result.moved == 1
    assert not (exports / "deals").exists()


def test_migrate_merges_with_fresh_derived_files(tmp_path: Path) -> None:
    exports = _migrate_tree(tmp_path)
    derived = tmp_path / "derived"
    fresh = derived / "labels" / "labels.json"
    fresh.parent.mkdir(parents=True)
    fresh.write_text("FRESH", encoding="utf-8")
    plan = build_migrate_plan(exports)
    # The fresh file collides (skipped); everything else still moves.
    assert len(plan.collisions) == 1
    assert len(plan.moves) == 4
    result = apply_migrate_plan(plan)
    assert result.moved == 4
    assert fresh.read_text(encoding="utf-8") == "FRESH"
    assert (derived / "deals").is_dir()


def test_migrate_plan_only_moves_nothing(tmp_path: Path) -> None:
    exports = _migrate_tree(tmp_path)
    result = runner.invoke(app, ["exports", "migrate", "--exports-dir", str(exports)])
    assert result.exit_code == 0, result.output
    assert "Plan only" in result.output
    assert (exports / "labels" / "labels.json").is_file()
    assert not (tmp_path / "derived").exists()


def test_migrate_cli_apply(tmp_path: Path) -> None:
    exports = _migrate_tree(tmp_path)
    result = runner.invoke(
        app,
        [
            "exports",
            "migrate",
            "--exports-dir",
            str(exports),
            "--plan-output",
            str(tmp_path / "plan.csv"),
            "--apply",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "5 file(s) moved" in result.output
    assert (tmp_path / "plan.csv").is_file()
    assert (tmp_path / "derived" / "labels" / "labels.json").is_file()


def test_migrate_refuses_overlapping_dirs(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    result = runner.invoke(
        app,
        [
            "exports",
            "migrate",
            "--exports-dir",
            str(exports),
            "--derived-dir",
            str(exports / "derived"),
        ],
    )
    assert result.exit_code != 0
    assert "overlaps" in result.output


def test_migrate_missing_exports_dir(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["exports", "migrate", "--exports-dir", str(tmp_path / "nope")],
    )
    assert result.exit_code != 0
    assert "No exports directory" in result.output
