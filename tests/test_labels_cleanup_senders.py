"""Labels cleanup-senders tests: detection, plan, and apply."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.labels_cleanup_senders as cleanup_senders
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI colour codes from CLI output."""
    return _ANSI_RE.sub("", text)


# Fictional oddballs: a nested one under an existing parent
# (Billing), a top-level one to rename, a top-level one whose
# display-name target already exists (collision), a nested one
# whose parent does not exist, and an unquoted sender label —
# which is NOT an oddball here. Plus plain labels and INBOX.
_LABELS = [
    {"id": "L-billing", "name": "Billing", "type": "user"},
    {
        "id": "L-nest",
        "name": 'Billing/"Acme Corp" <mail@acme.example>',
        "type": "user",
    },
    {
        "id": "L-top",
        "name": '"Sweet, Becky" <bsweet@example.com>',
        "type": "user",
    },
    {"id": "L-acme", "name": "Acme Corp", "type": "user"},
    {
        "id": "L-clash",
        "name": '"Acme Corp" <other@example.com>',
        "type": "user",
    },
    {
        "id": "L-orphan",
        "name": 'Missing/"Orphan Sender" <orphan@example.com>',
        "type": "user",
    },
    {"id": "L-unquoted", "name": "Mary <mary@example.com>", "type": "user"},
    {"id": "L-plain", "name": "Plain Label", "type": "user"},
    {"id": "INBOX", "name": "INBOX", "type": "system"},
]

_DETAILS = {
    "L-nest": {"id": "L-nest", "messagesTotal": 3},
    "L-top": {"id": "L-top", "messagesTotal": 1},
    "L-clash": {"id": "L-clash", "messagesTotal": 2},
    "L-orphan": {"id": "L-orphan", "messagesTotal": 4},
    "L-unquoted": {"id": "L-unquoted", "messagesTotal": 9},
}


def _details_file(tmp_path: Path) -> Path:
    path = tmp_path / "joined_label_details.json"
    path.write_text(
        json.dumps(
            [
                {"id": label_id, "messagesTotal": detail["messagesTotal"]}
                for label_id, detail in _DETAILS.items()
            ]
        ),
        encoding="utf-8",
    )
    return path


def _service(
    *,
    labels: list[dict] | None = None,
    label_details: dict | None = None,
    pages_by_label_ids: dict | None = None,
) -> FakeService:
    # The service's label details simulate the post-move state: a
    # labels.get on the nested oddball after its messages moved
    # reads empty (messagesTotal 0), so the delete proceeds. The
    # plan's counts come from the details FILE (3), not from get.
    if label_details is None:
        label_details = {
            label_id: dict(detail, messagesTotal=0) if label_id == "L-nest" else detail
            for label_id, detail in _DETAILS.items()
        }
    return FakeService(
        # Deep-copy the label dicts: FakeLabels.patch renames them
        # in place, and sharing _LABELS across tests would let one
        # test's apply rewrite the fixture for the next test.
        labels=[dict(item) for item in (labels if labels is not None else _LABELS)],
        label_details=label_details,
        pages_by_label_ids=pages_by_label_ids
        or {
            ("L-nest",): {
                None: {"messages": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]}
            },
        },
    )


def test_detection_yields_nested_and_top_level_only(tmp_path: Path) -> None:
    plan = cleanup_senders.build_cleanup_senders_plan(
        _service(), details_path=_details_file(tmp_path)
    )
    assert [(op.op, op.label, op.target, op.messages) for op in plan.ops] == [
        (
            "move",
            'Billing/"Acme Corp" <mail@acme.example>',
            "Billing",
            3,
        ),
        ("rename", '"Sweet, Becky" <bsweet@example.com>', "Sweet, Becky", 1),
    ]
    # The collision, the missing parent, and the unquoted sender are
    # all out of the plan — the first two named in skipped.
    assert len(plan.skipped) == 2
    assert any(
        "Acme Corp" in note and "already exists" in note for note in plan.skipped
    )
    assert any("Missing" in note and "does not exist" in note for note in plan.skipped)
    assert plan.counts_source.startswith("details file")


def test_is_sender_label_requires_quoted_display() -> None:
    assert cleanup_senders.is_sender_label('"Sweet, Becky" <a@example.com>')
    assert cleanup_senders.is_sender_label('Billing/"Acme Corp" <mail@acme.example>')
    # Unquoted sender labels are a different population: not oddballs.
    assert not cleanup_senders.is_sender_label("Mary <mary@example.com>")
    assert not cleanup_senders.is_sender_label("Plain Label")
    assert not cleanup_senders.is_sender_label("Games/~Steam~")


def test_display_name_strips_quotes_and_address() -> None:
    assert (
        cleanup_senders.display_name('"Sweet, Becky" <bsweet@example.com>')
        == "Sweet, Becky"
    )
    assert (
        cleanup_senders.display_name(
            '"studentsupport@fullsail.com" <studentsupport@fullsail.com>'
        )
        == "studentsupport@fullsail.com"
    )
    assert cleanup_senders.display_name('"" <a@example.com>') is None


def test_unknown_count_is_never_zero(tmp_path: Path) -> None:
    # Drop the nested oddball from the details file: no count must
    # mean "skipped", never "empty, safe to delete".
    path = tmp_path / "joined_label_details.json"
    path.write_text(
        json.dumps(
            [
                {"id": label_id, "messagesTotal": detail["messagesTotal"]}
                for label_id, detail in _DETAILS.items()
                if label_id != "L-nest"
            ]
        ),
        encoding="utf-8",
    )
    plan = cleanup_senders.build_cleanup_senders_plan(_service(), details_path=path)
    assert [op.label for op in plan.ops] == ['"Sweet, Becky" <bsweet@example.com>']
    assert any("no message count" in note for note in plan.skipped)


def test_plan_csv_columns_and_contents(tmp_path: Path) -> None:
    plan = cleanup_senders.build_cleanup_senders_plan(
        _service(), details_path=_details_file(tmp_path)
    )
    out = tmp_path / "plan.csv"
    cleanup_senders.write_cleanup_senders_plan_csv(plan, out)
    with out.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [set(row) for row in rows] == [{"op", "label", "target", "messages"}] * len(
        rows
    )
    assert rows == [
        {
            "op": "move",
            "label": 'Billing/"Acme Corp" <mail@acme.example>',
            "target": "Billing",
            "messages": "3",
        },
        {
            "op": "rename",
            "label": '"Sweet, Becky" <bsweet@example.com>',
            "target": "Sweet, Becky",
            "messages": "1",
        },
    ]


def test_quota_estimate() -> None:
    plan = cleanup_senders.CleanupSendersPlan(
        ops=[
            cleanup_senders.CleanupSenderOp(
                op="move",
                label='Billing/"Acme Corp" <mail@acme.example>',
                target="Billing",
                messages=1500,
                label_id="L-nest",
            ),
            cleanup_senders.CleanupSenderOp(
                op="rename",
                label='"Sweet, Becky" <bsweet@example.com>',
                target="Sweet, Becky",
                messages=1,
                label_id="L-top",
            ),
        ]
    )
    # 1 list + 3 list pages (1500/500) * 5 + 2 batchModify * 50
    # + 1 delete * 5 + 1 empty re-check + 1 patch * 5 = 127.
    assert plan.estimated_apply_units == 127
    lines = cleanup_senders.cleanup_senders_plan_summary(plan)
    assert any("estimated apply cost: 127 quota units" in line for line in lines)


def test_cli_plan_only_makes_no_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    details = _details_file(tmp_path)
    result = runner.invoke(
        app,
        ["labels", "cleanup-senders", "--details", str(details)],
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "1 move(s)" in output
    assert "1 rename(s)" in output
    assert 'Billing/"Acme Corp" <mail@acme.example> -> Billing' in output
    assert '"Sweet, Becky" <bsweet@example.com> -> Sweet, Becky' in output
    assert "quota units" in output
    assert "Plan only — re-run with --apply to execute it." in output
    assert service.messages_api.batch_modify_calls == []
    assert service.labels_api.deleted == []
    assert service.labels_api.patched == []


def test_cli_apply_moves_then_deletes_and_renames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    details = _details_file(tmp_path)
    result = runner.invoke(
        app,
        ["labels", "cleanup-senders", "--details", str(details), "--apply"],
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "3 message(s) moved, 1 label(s) renamed, 1 label(s) deleted." in output
    assert service.messages_api.batch_modify_calls == [
        {
            "userId": "me",
            "body": {
                "ids": ["m1", "m2", "m3"],
                "addLabelIds": ["L-billing"],
                "removeLabelIds": ["L-nest"],
            },
        }
    ]
    assert service.labels_api.deleted == ["L-nest"]
    assert service.labels_api.patched == [{"id": "L-top", "name": "Sweet, Becky"}]
    # Plan-time skips are reviewed in the plan, not apply failures.
    assert "2 skipped:" in output


def test_apply_skips_vanished_oddball(tmp_path: Path) -> None:
    plan = cleanup_senders.build_cleanup_senders_plan(
        _service(), details_path=_details_file(tmp_path)
    )
    # The apply-time service no longer carries the nested oddball:
    # it vanished since the plan, so its move is skipped, not acted on.
    gone = [label for label in _LABELS if label["id"] != "L-nest"]
    service = _service(labels=gone)
    result = cleanup_senders.apply_cleanup_senders_plan(
        service, plan, details_path=_details_file(tmp_path)
    )
    assert result.renamed == 1
    assert result.deleted == 0
    assert result.moved == 0
    assert len(result.skipped) == 1
    assert "no longer a sender label" in result.skipped[0]
    assert service.labels_api.deleted == []


def test_apply_does_not_delete_non_empty_label_after_move(
    tmp_path: Path,
) -> None:
    plan = cleanup_senders.build_cleanup_senders_plan(
        _service(), details_path=_details_file(tmp_path)
    )
    # The move runs, but the empty re-check still sees messages:
    # the label must NOT be deleted.
    details = dict(_DETAILS)
    details["L-nest"] = {
        "id": "L-nest",
        "name": 'Billing/"Acme Corp" <mail@acme.example>',
        "type": "user",
        "messagesTotal": 2,
    }
    service = _service(label_details=details)
    result = cleanup_senders.apply_cleanup_senders_plan(
        service, plan, details_path=_details_file(tmp_path)
    )
    assert service.messages_api.batch_modify_calls != []
    assert service.labels_api.deleted == []
    assert result.deleted == 0
    assert len(result.skipped) == 1
    assert "still holds 2 message(s)" in result.skipped[0]
    assert "NOT deleted" in result.skipped[0]


def test_apply_rechecks_rename_target_still_free(tmp_path: Path) -> None:
    plan = cleanup_senders.build_cleanup_senders_plan(
        _service(), details_path=_details_file(tmp_path)
    )
    # At apply time a different label now owns the rename target.
    taken = [
        dict(label, name="Sweet, Becky") if label["id"] == "L-plain" else label
        for label in _LABELS
    ]
    service = _service(labels=taken)
    result = cleanup_senders.apply_cleanup_senders_plan(
        service, plan, details_path=_details_file(tmp_path)
    )
    assert result.renamed == 0
    assert service.labels_api.patched == []
    # The fresh plan rebuilt at apply time already drops the rename
    # (its target is taken), so the re-check skips it as no longer
    # planned — the rename never reaches the patch call.
    assert len(result.skipped) == 1
    assert "no longer a sender label" in result.skipped[0]
