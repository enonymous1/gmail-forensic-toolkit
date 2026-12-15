"""Labels cleanup tests: the plan, the dry run, and the apply."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.labels_cleanup as cleanup
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService
from tests.test_gmail_api import _http_error

runner = CliRunner()

# A small review folder: Brand A has one label to remove (rename),
# Brand B has two (delete both, create the brand), Brand C has one
# label to remove but no brand to create (delete, no create).
_REMOVE = [
    ("A", "A News <a@example.com>", "10"),
    ("B", "B One <b1@example.com>", "600"),
    ("B", "B Two <b2@example.com>", "5"),
    ("C", "C News <c@example.com>", "3"),
]
_CREATE = ["A", "B"]


def _review_dir(tmp_path: Path) -> Path:
    review = tmp_path / "brand-label-review"
    review.mkdir()
    with (review / "labels-to-remove.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(["brand", "label", "messages", "reason"])
        writer.writerows(_REMOVE)
    with (review / "labels-to-create.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(["brand"])
        for brand in _CREATE:
            writer.writerow([brand])
    return review


def test_build_cleanup_plan(tmp_path: Path) -> None:
    plan = cleanup.build_cleanup_plan(_review_dir(tmp_path))
    # Brand A: one label, brand to create -> rename.
    assert plan.renames == [
        cleanup.RenameOp(brand="A", old_name="A News <a@example.com>", messages=10)
    ]
    # Brand B: two labels -> delete both, create the brand.
    # Brand C: one label, no brand to create -> delete, no create.
    assert [(op.brand, op.name) for op in plan.deletes] == [
        ("B", "B One <b1@example.com>"),
        ("B", "B Two <b2@example.com>"),
        ("C", "C News <c@example.com>"),
    ]
    assert plan.creates == [cleanup.CreateOp(brand="B")]
    assert plan.messages_preserved == 10
    assert plan.messages_under_deleted == 608
    assert plan.label_calls == 1 + 3 + 1


def test_build_cleanup_plan_missing_csv(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        cleanup.build_cleanup_plan(tmp_path / "no-such-dir")


def test_write_plan_csv_full(tmp_path: Path) -> None:
    plan = cleanup.build_cleanup_plan(_review_dir(tmp_path))
    path = tmp_path / "plan.csv"
    assert cleanup.write_plan_csv(plan, path) == path
    rows = list(csv.DictReader(path.open(newline="", encoding="utf-8")))
    assert rows == [
        {
            "operation": "rename",
            "brand": "A",
            "old_label": "A News <a@example.com>",
            "new_label": "A",
            "messages": "10",
        },
        {
            "operation": "delete",
            "brand": "B",
            "old_label": "B One <b1@example.com>",
            "new_label": "",
            "messages": "600",
        },
        {
            "operation": "delete",
            "brand": "B",
            "old_label": "B Two <b2@example.com>",
            "new_label": "",
            "messages": "5",
        },
        {
            "operation": "delete",
            "brand": "C",
            "old_label": "C News <c@example.com>",
            "new_label": "",
            "messages": "3",
        },
        {
            "operation": "create",
            "brand": "B",
            "old_label": "",
            "new_label": "B",
            "messages": "",
        },
    ]


def test_write_plan_csv_renames_only(tmp_path: Path) -> None:
    plan = cleanup.build_cleanup_plan(_review_dir(tmp_path))
    path = tmp_path / "renames.csv"
    cleanup.write_plan_csv(plan, path, renames_only=True)
    rows = list(csv.DictReader(path.open(newline="", encoding="utf-8")))
    assert rows == [
        {
            "operation": "rename",
            "brand": "A",
            "old_label": "A News <a@example.com>",
            "new_label": "A",
            "messages": "10",
        },
    ]


def test_cleanup_dry_run_writes_plan_csv(tmp_path: Path) -> None:
    review = _review_dir(tmp_path)
    plan_path = tmp_path / "cleanup-plan.csv"
    result = runner.invoke(
        app,
        [
            "labels",
            "cleanup",
            "--review-dir",
            str(review),
            "--dry-run",
            "--renames-only",
            "--plan-output",
            str(plan_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert f"Plan written to {plan_path}" in result.output
    assert "Dry run — no API calls were made." in result.output
    rows = list(csv.DictReader(plan_path.open(newline="", encoding="utf-8")))
    assert len(rows) == 1
    assert rows[0]["operation"] == "rename"
    assert rows[0]["old_label"] == "A News <a@example.com>"
    assert rows[0]["new_label"] == "A"


def test_cleanup_dry_run(tmp_path: Path) -> None:
    review = _review_dir(tmp_path)
    result = runner.invoke(
        app, ["labels", "cleanup", "--review-dir", str(review), "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "1 rename(s)" in result.output
    assert "3 delete(s)" in result.output
    assert "1 create(s)" in result.output
    assert "5 API call(s)" in result.output
    assert "608" in result.output
    assert "Dry run — no API calls were made." in result.output


def test_cleanup_dry_run_renames_only(tmp_path: Path) -> None:
    review = _review_dir(tmp_path)
    result = runner.invoke(
        app,
        [
            "labels",
            "cleanup",
            "--review-dir",
            str(review),
            "--dry-run",
            "--renames-only",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "1 rename(s)" in result.output
    assert "10 message(s)" in result.output
    assert "1 API call(s)" in result.output
    # The deletes, creates, and the message count under the deleted
    # labels are not part of the rename-only plan.
    assert "delete(s)" not in result.output
    assert "create(s)" not in result.output
    assert "608" not in result.output
    assert "Dry run — no API calls were made." in result.output


def _fake_service(
    call_errors: dict[str, Exception] | None = None,
) -> FakeService:
    return FakeService(
        labels=[
            {"id": "L1", "name": "A News <a@example.com>"},
            {"id": "L2", "name": "B One <b1@example.com>"},
            {"id": "L3", "name": "B Two <b2@example.com>"},
            {"id": "L4", "name": "C News <c@example.com>"},
        ],
        label_call_errors=call_errors,
    )


def test_cleanup_apply_labels_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = _review_dir(tmp_path)
    service = _fake_service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    result = runner.invoke(app, ["labels", "cleanup", "--review-dir", str(review)])
    assert result.exit_code == 0, result.output
    # Brand A renamed; Brand B created; the three others deleted.
    assert service.labels_api.patched == [
        {"id": "L1", "name": "A"},
    ]
    assert [body["name"] for body in service.labels_api.created] == ["B"]
    assert service.labels_api.deleted == ["L2", "L3", "L4"]
    assert "1 renamed, 3 deleted, 1 created." in result.output


def test_cleanup_apply_renames_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = _review_dir(tmp_path)
    service = _fake_service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    result = runner.invoke(
        app, ["labels", "cleanup", "--review-dir", str(review), "--renames-only"]
    )
    assert result.exit_code == 0, result.output
    # Only the rename runs: Brand A renamed, nothing created or deleted.
    assert service.labels_api.patched == [
        {"id": "L1", "name": "A"},
    ]
    assert service.labels_api.created == []
    assert service.labels_api.deleted == []
    assert "1 renamed, 0 deleted, 0 created." in result.output


def test_cleanup_apply_skips_missing_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = _review_dir(tmp_path)
    service = FakeService(labels=[{"id": "L1", "name": "A News <a@example.com>"}])
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    result = runner.invoke(app, ["labels", "cleanup", "--review-dir", str(review)])
    assert result.exit_code == 0, result.output
    assert "3 skipped" in result.output
    assert "label not found" in result.output


def test_cleanup_apply_logs_per_label_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each applied operation logs its own line with the label name.

    The audit trail for a live run: the rename, the create, and each
    delete name the label they touched, so the log — not just the
    plan CSV — shows what actually changed. Asserted on the log
    file itself: the CLI callback's ``force=True`` basicConfig
    detaches caplog's handler, so caplog cannot see a CLI run.
    """
    review = _review_dir(tmp_path)
    service = _fake_service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    log_path = tmp_path / "api.log"
    result = runner.invoke(
        app,
        [
            "--log-file",
            str(log_path),
            "labels",
            "cleanup",
            "--review-dir",
            str(review),
        ],
    )
    assert result.exit_code == 0, result.output
    content = log_path.read_text(encoding="utf-8")
    assert "Renamed 'A News <a@example.com>' -> 'A'" in content
    assert "Created label 'B'" in content
    assert "Deleted label 'B One <b1@example.com>'" in content
    assert "Deleted label 'B Two <b2@example.com>'" in content
    assert "Deleted label 'C News <c@example.com>'" in content


def test_cleanup_apply_logs_skipped_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipped labels are logged with their reason, not just printed.

    The 2.46.1 run's 35 skips went to the terminal only; the log
    file had no record of them. A skip now logs a warning as it
    happens, so the log shows what did not change and why.
    """
    review = _review_dir(tmp_path)
    service = FakeService(labels=[{"id": "L1", "name": "A News <a@example.com>"}])
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    log_path = tmp_path / "api.log"
    result = runner.invoke(
        app,
        [
            "--log-file",
            str(log_path),
            "labels",
            "cleanup",
            "--review-dir",
            str(review),
        ],
    )
    assert result.exit_code == 0, result.output
    content = log_path.read_text(encoding="utf-8")
    assert "Skipped delete: label not found: 'B One <b1@example.com>'" in content
    assert "Skipped delete: label not found: 'B Two <b2@example.com>'" in content
    assert "Skipped delete: label not found: 'C News <c@example.com>'" in content


def test_cleanup_apply_skips_failed_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete Gmail refuses (HTTP 400) is skipped; the run continues.

    Regression test for the 2026-11-11 live run, which died on
    ``labels.delete`` returning 400 failedPrecondition for a plain
    user label no filter referenced. One bad label must not abort
    the other four thousand.
    """
    review = _review_dir(tmp_path)
    service = _fake_service({"delete:L3": _http_error(400)})
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    log_path = tmp_path / "api.log"
    result = runner.invoke(
        app,
        [
            "--log-file",
            str(log_path),
            "labels",
            "cleanup",
            "--review-dir",
            str(review),
        ],
    )
    assert result.exit_code == 0, result.output
    assert service.labels_api.deleted == ["L2", "L4"]
    assert "1 renamed, 2 deleted, 1 created." in result.output
    assert "1 skipped" in result.output
    assert "HTTP 400" in result.output
    content = log_path.read_text(encoding="utf-8")
    assert "Skipped delete: HTTP 400: 'B Two <b2@example.com>'" in content


def test_cleanup_apply_failed_delete_other_status_aborts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 500 on a delete still aborts: that is environmental, not the label."""
    review = _review_dir(tmp_path)
    service = _fake_service({"delete:L3": _http_error(500)})
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    result = runner.invoke(app, ["labels", "cleanup", "--review-dir", str(review)])
    assert result.exit_code != 0
    assert service.labels_api.deleted == ["L2"]


def test_cleanup_apply_skips_failed_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A create Gmail refuses (HTTP 400) is skipped; deletes still run."""
    review = _review_dir(tmp_path)
    service = _fake_service({"create:B": _http_error(400)})
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    result = runner.invoke(app, ["labels", "cleanup", "--review-dir", str(review)])
    assert result.exit_code == 0, result.output
    assert service.labels_api.created == []
    assert service.labels_api.deleted == ["L2", "L3", "L4"]
    assert "1 renamed, 3 deleted, 0 created." in result.output
    assert "1 skipped" in result.output
    assert "HTTP 400" in result.output


def test_cleanup_apply_skips_failed_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename Gmail refuses (HTTP 400) is skipped; the rest still runs."""
    review = _review_dir(tmp_path)
    service = _fake_service({"patch:L1": _http_error(400)})
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    result = runner.invoke(app, ["labels", "cleanup", "--review-dir", str(review)])
    assert result.exit_code == 0, result.output
    assert service.labels_api.patched == []
    assert service.labels_api.deleted == ["L2", "L3", "L4"]
    assert "0 renamed, 3 deleted, 1 created." in result.output
    assert "1 skipped" in result.output
    assert "HTTP 400" in result.output
