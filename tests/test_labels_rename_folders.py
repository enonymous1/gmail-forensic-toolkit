"""Labels rename-folders tests: plan-first folder renames to live spellings."""

from __future__ import annotations

import csv
import re
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.labels_rename_folders as rename_folders
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI colour codes from CLI output."""
    return _ANSI_RE.sub("", text)


# Fictional drift pairs: Homedepot -> Home Depot (spelling drift),
# GitHub -> Github (case-only). Acme is exact (no rename). BadName
# pairs with the illegal label "Bad: Name" (a colon cannot be a
# Windows directory name). Orphan Brand has no live label at all.
_DIRS = ["Homedepot", "GitHub", "Acme", "BadName", "Orphan Brand"]

_LABELS = [
    {"id": "L-hd", "name": "Home Depot", "type": "user"},
    {"id": "L-gh", "name": "Github", "type": "user"},
    {"id": "L-acme", "name": "Acme", "type": "user"},
    {"id": "L-bad", "name": "Bad: Name", "type": "user"},
    {"id": "INBOX", "name": "INBOX", "type": "system"},
    {"id": "L-nested", "name": "INBOX/By Sender/Someone", "type": "user"},
]


def _report(folder: Path, brand: str | None, name: str) -> None:
    """One fake report under *folder*/<sender>/, with or without frontmatter."""
    sender_dir = folder / "someone_at_example_com"
    sender_dir.mkdir(parents=True, exist_ok=True)
    if brand is None:
        body = "No frontmatter here.\n"
    else:
        body = f"---\nBrand: {brand}\nSubject: Test\n---\n\nBody\n"
    (sender_dir / name).write_text(body, encoding="utf-8")


def _exports_dir(tmp_path: Path, dirs: list[str] | None = None) -> Path:
    """Fake exports dir: one folder per brand, with reports in the drift ones."""
    names = dirs if dirs is not None else _DIRS
    exports = tmp_path / "exports"
    for name in names:
        (exports / name).mkdir(parents=True)
    if "Homedepot" in names:
        # 4 reports, 2 carrying the old brand in frontmatter, 1
        # already carrying the new spelling, 1 with no frontmatter —
        # plus a .md inside a .attachments dir, which is not a report.
        homedepot = exports / "Homedepot"
        _report(homedepot, "Homedepot", "2026-01-01_0000_One.md")
        _report(homedepot, "Homedepot", "2026-01-02_0000_Two.md")
        _report(homedepot, "Home Depot", "2026-01-03_0000_Three.md")
        _report(homedepot, None, "2026-01-04_0000_Four.md")
        attach = (
            homedepot / "someone_at_example_com" / "2026-01-01_0000_One.attachments"
        )
        attach.mkdir(parents=True)
        (attach / "note.md").write_text("attachment, not a report", encoding="utf-8")
    if "GitHub" in names:
        # A single report carrying the old brand.
        _report(exports / "GitHub", "GitHub", "2026-01-01_0000_One.md")
    (exports / "index.db").write_text("not a directory", encoding="utf-8")
    return exports


def _service(labels: list[dict] | None = None) -> FakeService:
    return FakeService(labels=list(labels if labels is not None else _LABELS))


def test_build_plan_pairs_counts_and_case_only(tmp_path: Path) -> None:
    plan = rename_folders.build_rename_plan(
        _service(), _exports_dir(tmp_path, ["Homedepot", "GitHub", "Acme"])
    )
    assert [(op.directory, op.label) for op in plan.renames] == [
        ("GitHub", "Github"),
        ("Homedepot", "Home Depot"),
    ]
    by_dir = {op.directory: op for op in plan.renames}
    assert by_dir["Homedepot"].reports == 4
    assert by_dir["Homedepot"].frontmatter_old_brand == 2
    assert by_dir["Homedepot"].case_only is False
    assert by_dir["GitHub"].reports == 1
    assert by_dir["GitHub"].frontmatter_old_brand == 1
    assert by_dir["GitHub"].case_only is True
    assert plan.report_count == 5
    assert plan.skipped == []


def test_build_plan_illegal_target_skipped(tmp_path: Path) -> None:
    plan = rename_folders.build_rename_plan(_service(), _exports_dir(tmp_path))
    assert [op.directory for op in plan.renames] == ["GitHub", "Homedepot"]
    assert len(plan.skipped) == 1
    assert "BadName" in plan.skipped[0]
    assert "not a legal directory name" in plan.skipped[0]


def test_build_plan_collision_not_planned(tmp_path: Path) -> None:
    # Both spellings already exist as folders: verify reports a
    # collision, not a drift pair, so nothing is planned for it.
    exports = _exports_dir(tmp_path, ["Homedepot", "Home Depot"])
    plan = rename_folders.build_rename_plan(_service(), exports)
    assert plan.renames == []
    assert plan.skipped == []


def test_destination_state(tmp_path: Path) -> None:
    source = tmp_path / "Source"
    source.mkdir()
    assert rename_folders._destination_state(source, tmp_path / "Missing") == "free"
    other = tmp_path / "Other"
    other.mkdir()
    assert rename_folders._destination_state(source, other) == "occupied"
    # A symlink to the source resolves to the source itself: the
    # "same" branch a case-only rename takes on a case-insensitive
    # filesystem.
    link = tmp_path / "Link"
    link.symlink_to(source, target_is_directory=True)
    assert rename_folders._destination_state(source, link) == "same"


def test_cli_plan_only_makes_no_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exports = _exports_dir(tmp_path, ["Homedepot", "GitHub", "Acme"])
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service", lambda: _service()
    )
    result = runner.invoke(
        app, ["labels", "rename-folders", "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "2 folder(s) to rename" in output
    assert "Homedepot -> Home Depot" in output
    assert "GitHub -> Github (case-only)" in output
    assert "4 report(s), 2 with the old brand in frontmatter" in output
    assert "Plan only — re-run with --apply to execute it." in output
    assert "renames folders only" in output
    assert (exports / "Homedepot").is_dir()
    assert not (exports / "Home Depot").exists()


def test_cli_apply_renames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exports = _exports_dir(tmp_path, ["Homedepot", "GitHub", "Acme"])
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service", lambda: _service()
    )
    result = runner.invoke(
        app,
        ["labels", "rename-folders", "--exports-dir", str(exports), "--apply"],
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "2 folder(s) renamed, 0 skipped, 0 failed." in output
    assert "index update" in output
    assert not (exports / "Homedepot").exists()
    assert (exports / "Home Depot").is_dir()
    # Case-only rename (GitHub -> Github): assert on entry names, since
    # exists() cannot tell the two apart on case-insensitive NTFS.
    names = {entry.name for entry in exports.iterdir()}
    assert "Github" in names
    assert "GitHub" not in names
    # The reports moved with the folder.
    assert (
        exports / "Home Depot" / "someone_at_example_com" / "2026-01-01_0000_One.md"
    ).is_file()


def test_cli_apply_with_plan_skip_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A plan-time skip (an illegal target) is reviewed in the plan,
    # not a failure of the apply: the apply renames everything it
    # was asked to and exits 0.
    exports = _exports_dir(tmp_path)
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service", lambda: _service()
    )
    result = runner.invoke(
        app,
        ["labels", "rename-folders", "--exports-dir", str(exports), "--apply"],
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "2 folder(s) renamed, 0 skipped, 0 failed." in output
    assert "1 skipped:" in output
    assert "BadName" in output
    assert (exports / "BadName").is_dir()


class _ChangingLabelsService:
    """labels.list returns the full list once, then without one label.

    The CLI lists twice — once to build the plan, once at apply
    time to re-check it — so this stub makes a label vanish between
    the two, exercising the apply-time skip through the CLI.
    """

    def __init__(self, labels: list[dict], drop_after_first: str) -> None:
        self._labels = labels
        self._drop = drop_after_first
        self._calls = 0

    def users(self) -> _ChangingLabelsService:
        return self

    def labels(self) -> _ChangingLabelsService:
        return self

    def list(self, userId: str = "me") -> _ChangingLabelsService:
        return self

    def execute(self) -> dict:
        self._calls += 1
        names = (
            self._labels
            if self._calls == 1
            else [item for item in self._labels if item["name"] != self._drop]
        )
        return {"labels": names}


def test_cli_apply_with_apply_skip_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exports = _exports_dir(tmp_path, ["Homedepot", "GitHub", "Acme"])
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service",
        lambda: _ChangingLabelsService(_LABELS, "Home Depot"),
    )
    result = runner.invoke(
        app,
        ["labels", "rename-folders", "--exports-dir", str(exports), "--apply"],
    )
    assert result.exit_code == 1, _plain(result.output)
    output = _plain(result.output)
    assert "1 folder(s) renamed, 1 skipped, 0 failed." in output
    assert "Homedepot" in output
    assert (exports / "Homedepot").is_dir()
    assert (exports / "Github").is_dir()


def test_cli_plan_output_csv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exports = _exports_dir(tmp_path, ["Homedepot", "GitHub", "Acme"])
    plan_path = tmp_path / "rename-plan.csv"
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service", lambda: _service()
    )
    result = runner.invoke(
        app,
        [
            "labels",
            "rename-folders",
            "--exports-dir",
            str(exports),
            "--plan-output",
            str(plan_path),
        ],
    )
    assert result.exit_code == 0, _plain(result.output)
    assert f"Plan written to {plan_path}" in _plain(result.output)
    with plan_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [set(row) for row in rows] == [
        {"directory", "label", "normalized_key", "reports", "frontmatter_old_brand"}
    ] * len(rows)
    assert len(rows) == 2
    by_dir = {row["directory"]: row for row in rows}
    assert by_dir["Homedepot"]["label"] == "Home Depot"
    assert by_dir["Homedepot"]["reports"] == "4"
    assert by_dir["Homedepot"]["frontmatter_old_brand"] == "2"
    assert by_dir["GitHub"]["label"] == "Github"
    assert by_dir["GitHub"]["reports"] == "1"
    assert by_dir["GitHub"]["frontmatter_old_brand"] == "1"


def test_apply_destination_appears_between_plan_and_apply(tmp_path: Path) -> None:
    exports = _exports_dir(tmp_path, ["Homedepot", "GitHub", "Acme"])
    service = _service()
    plan = rename_folders.build_rename_plan(service, exports)
    # New mail files a "Home Depot" folder after the plan was built.
    (exports / "Home Depot").mkdir()
    result = rename_folders.apply_rename_plan(service, plan)
    assert result.renamed == 1
    assert len(result.skipped) == 1
    assert "Homedepot" in result.skipped[0]
    assert "already exists" in result.skipped[0]
    assert (exports / "Homedepot").is_dir()
    assert (exports / "Home Depot").is_dir()
    assert (exports / "Github").is_dir()


def test_apply_label_changed_between_plan_and_apply(tmp_path: Path) -> None:
    exports = _exports_dir(tmp_path, ["Homedepot", "GitHub", "Acme"])
    plan = rename_folders.build_rename_plan(_service(), exports)
    # The live label vanished before the apply.
    gone = [label for label in _LABELS if label["name"] != "Home Depot"]
    result = rename_folders.apply_rename_plan(_service(gone), plan)
    assert result.renamed == 1
    assert len(result.skipped) == 1
    assert "Homedepot" in result.skipped[0]
    assert "no longer a name-drift pair" in result.skipped[0]
    assert (exports / "Homedepot").is_dir()
    # The same pair, but the live label respelled since the plan.
    # The plan is rebuilt after the first apply renamed GitHub, so
    # it holds only the Homedepot pair now.
    plan = rename_folders.build_rename_plan(_service(), exports)
    respelled = [
        {**label, "name": "Home Depot!"} if label["name"] == "Home Depot" else label
        for label in _LABELS
    ]
    result = rename_folders.apply_rename_plan(_service(respelled), plan)
    assert result.renamed == 0
    assert len(result.skipped) == 1
    assert "Homedepot" in result.skipped[0]


def test_apply_source_gone_between_plan_and_apply(tmp_path: Path) -> None:
    exports = _exports_dir(tmp_path, ["Homedepot", "GitHub", "Acme"])
    service = _service()
    plan = rename_folders.build_rename_plan(service, exports)
    shutil.rmtree(exports / "Homedepot")
    result = rename_folders.apply_rename_plan(service, plan)
    assert result.renamed == 1
    assert len(result.skipped) == 1
    assert "source folder is gone" in result.skipped[0]


def test_apply_failed_rename_does_not_stop_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exports = _exports_dir(tmp_path, ["Homedepot", "GitHub", "Acme"])
    service = _service()
    plan = rename_folders.build_rename_plan(service, exports)
    real_rename = rename_folders._rename_dir

    def _faulty(source: Path, dest: Path) -> None:
        if source.name == "Homedepot":
            raise OSError("simulated rename failure")
        real_rename(source, dest)

    monkeypatch.setattr(rename_folders, "_rename_dir", _faulty)
    result = rename_folders.apply_rename_plan(service, plan)
    assert result.renamed == 1
    assert len(result.failed) == 1
    assert "Homedepot" in result.failed[0]
    assert "rename failed" in result.failed[0]
    assert (exports / "Homedepot").is_dir()
    assert (exports / "Github").is_dir()


def test_cli_empty_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exports = _exports_dir(tmp_path, ["Acme"])
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service", lambda: _service()
    )
    result = runner.invoke(
        app, ["labels", "rename-folders", "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, _plain(result.output)
    assert "no name drift found." in _plain(result.output)


def test_cli_missing_exports_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service", lambda: _service()
    )
    result = runner.invoke(
        app,
        ["labels", "rename-folders", "--exports-dir", str(tmp_path / "nope")],
    )
    assert result.exit_code != 0
    assert "no such exports directory" in _plain(result.output)
