"""Labels cleanup tests: the plan, the dry run, and the apply."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.labels_cleanup as cleanup
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService

runner = CliRunner()

# A small review folder: Brand A has one label to remove (rename),
# Brand B has two (delete both, create the brand), Brand C has one
# label to remove and already has a brand label (delete, move its
# messages to the existing label).
_REMOVE = [
    ("A", "A News <a@example.com>", "10"),
    ("B", "B One <b1@example.com>", "600"),
    ("B", "B Two <b2@example.com>", "5"),
    ("C", "C News <c@example.com>", "3"),
]
_CREATE = ["A", "B"]
_KEEP = [("C", "C", "3")]


def _review_dir(tmp_path: Path) -> Path:
    review = tmp_path / "brand-label-review"
    review.mkdir()
    with (review / "labels-to-remove.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["brand", "label", "messages", "reason"])
        writer.writerows(_REMOVE)
    with (review / "labels-to-create.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["brand"])
        for brand in _CREATE:
            writer.writerow([brand])
    with (review / "labels-to-keep.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["brand", "label", "messages"])
        writer.writerows(_KEEP)
    return review


def test_build_cleanup_plan(tmp_path: Path) -> None:
    plan = cleanup.build_cleanup_plan(_review_dir(tmp_path))
    # Brand A: one label, brand to create -> rename.
    assert plan.renames == [
        cleanup.RenameOp(brand="A", old_name="A News <a@example.com>", messages=10)
    ]
    # Brand B: two labels -> delete both, create the brand.
    # Brand C: one label, brand already has a label (keep) -> delete,
    # move its messages to the existing label.
    assert [(op.brand, op.name) for op in plan.deletes] == [
        ("B", "B One <b1@example.com>"),
        ("B", "B Two <b2@example.com>"),
        ("C", "C News <c@example.com>"),
    ]
    assert plan.creates == [cleanup.CreateOp(brand="B")]
    assert plan.keep_labels == {"C": "C"}
    assert plan.messages_preserved == 10
    assert plan.messages_to_move == 608
    assert plan.label_calls == 1 + 3 + 1
    # 600 messages -> 2 list calls (500/page); 5 -> 1; 3 -> 1.
    assert plan.list_calls == 4
    # One batchModify per label (a call carries one add/remove pair):
    # 600 -> 1, 5 -> 1, 3 -> 1.
    assert plan.modify_calls == 3
    assert plan.total_calls_with_moves == 5 + 4 + 3


def test_build_cleanup_plan_missing_csv(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        cleanup.build_cleanup_plan(tmp_path / "no-such-dir")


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


def test_cleanup_dry_run_move_messages(tmp_path: Path) -> None:
    review = _review_dir(tmp_path)
    result = runner.invoke(
        app,
        [
            "labels",
            "cleanup",
            "--review-dir",
            str(review),
            "--dry-run",
            "--move-messages",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "4 messages.list call(s)" in result.output
    assert "3 batchModify call(s)" in result.output
    assert "12 API call(s)" in result.output


def _fake_service() -> FakeService:
    return FakeService(
        labels=[
            {"id": "L1", "name": "A News <a@example.com>"},
            {"id": "L2", "name": "B One <b1@example.com>"},
            {"id": "L3", "name": "B Two <b2@example.com>"},
            {"id": "L4", "name": "C News <c@example.com>"},
            {"id": "L5", "name": "C"},
        ],
        by_label={
            "L2": [f"m{i}" for i in range(600)],
            "L3": ["m600", "m601", "m602", "m603", "m604"],
            "L4": ["m605", "m606", "m607"],
        },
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
    # No messages moved without --move-messages.
    assert service.messages_api.batch_modify_calls == []
    assert "1 renamed, 3 deleted, 1 created." in result.output


def test_cleanup_apply_move_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = _review_dir(tmp_path)
    service = _fake_service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    result = runner.invoke(
        app,
        ["labels", "cleanup", "--review-dir", str(review), "--move-messages"],
    )
    assert result.exit_code == 0, result.output
    # Each deleted label's messages moved to the brand label, one
    # batchModify per label (a call carries one add/remove pair).
    # Brand B's two labels go to the created label ("label-new");
    # brand C's label goes to its existing label ("L5").
    assert len(service.messages_api.batch_modify_calls) == 3
    moved = sum(
        len(call["body"]["ids"]) for call in service.messages_api.batch_modify_calls
    )
    assert moved == 608
    targets = {
        tuple(call["body"]["addLabelIds"])
        for call in service.messages_api.batch_modify_calls
    }
    assert targets == {("label-new",), ("L5",)}
    assert "608 message(s) moved" in result.output
    assert service.labels_api.deleted == ["L2", "L3", "L4"]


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
