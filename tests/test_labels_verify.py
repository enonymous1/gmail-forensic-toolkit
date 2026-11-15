"""Labels verify tests: binding live labels to export brand folders."""

from __future__ import annotations

import csv
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.labels_verify as verify
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI colour codes from CLI output."""
    return _ANSI_RE.sub("", text)


# Fictional brand folders and live labels, one of each class:
# exact (Acme, Café, Individual), name drift (Wendys folder vs
# Wendy's label), folder with no label (Orphan Brand), label with no
# folder (Solo Label), and a folder-side collision (Home Depot and
# Homedepot folders under one live "Home Depot" label).
_DIRS = [
    "Acme",
    "Café",
    "Home Depot",
    "Homedepot",
    "Individual",
    "Orphan Brand",
    "Wendys",
    # Reserved top-level folders, not brands.
    "labels",
    "deals",
    "filters",
    "calendar",
]

_LABELS = [
    {"id": "L-acme", "name": "Acme", "type": "user"},
    {"id": "L-cafe", "name": "Café", "type": "user"},
    {"id": "L-hd", "name": "Home Depot", "type": "user"},
    {"id": "L-ind", "name": "Individual", "type": "user"},
    {"id": "L-wendys", "name": "Wendy's", "type": "user"},
    {"id": "L-solo", "name": "Solo Label", "type": "user"},
    # Excluded from the live side: system, category, nested.
    {"id": "INBOX", "name": "INBOX", "type": "system"},
    {"id": "TRASH", "name": "TRASH", "type": "system"},
    {"id": "CATEGORY_PROMOTIONS", "name": "CATEGORY_PROMOTIONS", "type": "system"},
    {"id": "L-nested", "name": "INBOX/By Sender/Someone", "type": "user"},
]


def _exports_dir(tmp_path: Path, dirs: list[str] | None = None) -> Path:
    """Fake exports dir: one folder per brand, plus a top-level file."""
    exports = tmp_path / "exports"
    for name in dirs if dirs is not None else _DIRS:
        (exports / name).mkdir(parents=True)
    (exports / "index.db").write_text("not a directory", encoding="utf-8")
    return exports


def _service(labels: list[dict] | None = None) -> FakeService:
    return FakeService(labels=list(labels if labels is not None else _LABELS))


def test_build_report_classes(tmp_path: Path) -> None:
    report = verify.build_verify_report(_service(), _exports_dir(tmp_path))
    assert report.directory_count == 7
    assert report.label_count == 6
    assert {row.kind for row in report.rows} == {
        "exact",
        "normalized-only",
        "collision",
        "directory-no-label",
        "label-no-directory",
    }
    exact = {(row.directory, row.label) for row in report.rows_of("exact")}
    assert exact == {("Acme", "Acme"), ("Café", "Café"), ("Individual", "Individual")}
    drift = [(row.directory, row.label) for row in report.rows_of("normalized-only")]
    assert drift == [("Wendys", "Wendy's")]
    assert [row.directory for row in report.rows_of("directory-no-label")] == [
        "Orphan Brand"
    ]
    assert [row.label for row in report.rows_of("label-no-directory")] == ["Solo Label"]


def test_exclusions_counted_and_invisible(tmp_path: Path) -> None:
    report = verify.build_verify_report(_service(), _exports_dir(tmp_path))
    assert (
        report.excluded_system,
        report.excluded_category,
        report.excluded_nested,
    ) == (2, 1, 1)
    names = {row.directory or row.label for row in report.rows}
    assert (
        not {"INBOX", "TRASH", "CATEGORY_PROMOTIONS", "INBOX/By Sender/Someone"} & names
    )


def test_reserved_dirs_and_files_excluded(tmp_path: Path) -> None:
    report = verify.build_verify_report(_service(), _exports_dir(tmp_path))
    names = {row.directory for row in report.rows}
    assert not {"labels", "deals", "filters", "calendar", "index.db"} & names


def test_collision_dir_side_lists_all_members(tmp_path: Path) -> None:
    report = verify.build_verify_report(_service(), _exports_dir(tmp_path))
    collisions = report.rows_of("collision")
    assert len(collisions) == 3
    assert {row.normalized_key for row in collisions} == {"homedepot"}
    assert {row.directory for row in collisions} == {"Home Depot", "Homedepot", ""}
    assert {row.label for row in collisions} == {"Home Depot"}


def test_collision_label_side_lists_all_members(tmp_path: Path) -> None:
    labels = [
        {"id": "L1", "name": "Dup", "type": "user"},
        {"id": "L2", "name": "DUP", "type": "user"},
    ]
    report = verify.build_verify_report(
        _service(labels), _exports_dir(tmp_path, ["Dup"])
    )
    collisions = report.rows_of("collision")
    assert len(collisions) == 3
    assert {row.label for row in collisions} == {"Dup", "DUP", ""}
    assert {row.directory for row in collisions} == {"Dup"}


def test_missing_exports_dir() -> None:
    with pytest.raises(ValueError, match="no such exports directory"):
        verify.build_verify_report(_service(), Path("/tmp/does-not-exist-verify"))


def test_verify_summary_clean_tree(tmp_path: Path) -> None:
    labels = [
        {"id": "L1", "name": "Acme", "type": "user"},
        {"id": "L2", "name": "Individual", "type": "user"},
    ]
    report = verify.build_verify_report(
        _service(labels), _exports_dir(tmp_path, ["Acme", "Individual"])
    )
    summary = "\n".join(verify.verify_summary(report))
    assert "2 exact match(es)" in summary
    assert "All labels bound — no drift." in summary


def test_cli_verify_prints_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exports = _exports_dir(tmp_path)
    service = _service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    result = runner.invoke(app, ["labels", "verify", "--exports-dir", str(exports)])
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "7 brand director(ies)" in output
    assert "1 director(ies) with no live label" in output
    assert "directorie(s)" not in output
    assert "6 live label(s)" in output
    assert "3 exact match(es)" in output
    assert "1 name drift" in output
    assert "Wendys -> Wendy's" in output
    assert "Orphan Brand" in output
    assert "Solo Label" in output
    assert "Excluded from the live side: 2 system, 1 category, 1 nested" in output
    assert "[homedepot]" in output


def test_cli_verify_plan_output_csv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exports = _exports_dir(tmp_path)
    plan_path = tmp_path / "verify-plan.csv"
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service", lambda: _service()
    )
    result = runner.invoke(
        app,
        [
            "labels",
            "verify",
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
        {"class", "directory", "label", "normalized_key"}
    ] * len(rows)
    by_class: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        by_class.setdefault(row["class"], []).append(row)
    assert len(by_class["exact"]) == 3
    assert len(by_class["normalized-only"]) == 1
    assert by_class["normalized-only"][0]["directory"] == "Wendys"
    assert by_class["normalized-only"][0]["label"] == "Wendy's"
    assert len(by_class["collision"]) == 3
    assert len(by_class["directory-no-label"]) == 1
    assert len(by_class["label-no-directory"]) == 1
    assert len(rows) == 9


def test_cli_verify_label_no_dir_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exports = _exports_dir(tmp_path, ["Acme"])
    labels = [{"id": "L-acme", "name": "Acme", "type": "user"}] + [
        {"id": f"L-{n}", "name": f"Solo {n:02d}", "type": "user"} for n in range(25)
    ]
    plan_path = tmp_path / "verify-plan.csv"
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service", lambda: _service(labels)
    )
    result = runner.invoke(
        app,
        [
            "labels",
            "verify",
            "--exports-dir",
            str(exports),
            "--plan-output",
            str(plan_path),
        ],
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "25 live label(s) with no directory" in output
    assert "Solo 00" in output
    assert "Solo 19" in output
    assert "Solo 20" not in output
    assert "... and 5 more — use --plan-output for the full list" in output
    with plan_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len([row for row in rows if row["class"] == "label-no-directory"]) == 25


def test_cli_verify_missing_exports_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "gmail_toolkit.cli.labels.get_gmail_service", lambda: _service()
    )
    result = runner.invoke(
        app, ["labels", "verify", "--exports-dir", str(tmp_path / "nope")]
    )
    assert result.exit_code != 0
    assert "no such exports directory" in _plain(result.output)
