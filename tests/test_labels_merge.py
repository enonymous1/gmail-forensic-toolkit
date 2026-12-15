"""Labels merge tests: detection, survivor, plan, and apply."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.labels_merge as merge
from gmail_toolkit.branding import CANONICAL_BRAND_NAMES, canonical_brand_name
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService
from tests.test_gmail_api import _http_error

runner = CliRunner()

# Two duplicate pairs (Home Depot with mail on both sides, Pizza Hut
# with an empty loser), one both-empty pair (GigWork), one solo
# label, and the system INBOX — which a user label "Inbox" would
# collide with if system labels were not left out first.
_LABELS = [
    {"id": "L-hd-squash", "name": "Homedepot", "type": "user"},
    {"id": "L-hd", "name": "Home Depot", "type": "user"},
    {"id": "L-ph-squash", "name": "Pizzahut", "type": "user"},
    {"id": "L-ph", "name": "Pizza Hut", "type": "user"},
    {"id": "L-gw1", "name": "GigWork", "type": "user"},
    {"id": "L-gw2", "name": "Gig-Work", "type": "user"},
    {"id": "L-inbox-user", "name": "Inbox", "type": "user"},
    {"id": "INBOX", "name": "INBOX", "type": "system"},
    {"id": "L-solo", "name": "Solo Label", "type": "user"},
    {"id": "L-empty1", "name": "Old Empty Label", "type": "user"},
    {"id": "TRASH", "name": "TRASH", "type": "system"},
]

_DETAILS = {
    "L-hd-squash": {
        "id": "L-hd-squash",
        "name": "Homedepot",
        "type": "user",
        "messagesTotal": 3,
    },
    "L-hd": {
        "id": "L-hd",
        "name": "Home Depot",
        "type": "user",
        "messagesTotal": 5,
    },
    "L-ph-squash": {
        "id": "L-ph-squash",
        "name": "Pizzahut",
        "type": "user",
        "messagesTotal": 0,
    },
    "L-ph": {
        "id": "L-ph",
        "name": "Pizza Hut",
        "type": "user",
        "messagesTotal": 7,
    },
    "L-gw1": {
        "id": "L-gw1",
        "name": "GigWork",
        "type": "user",
        "messagesTotal": 0,
    },
    "L-gw2": {
        "id": "L-gw2",
        "name": "Gig-Work",
        "type": "user",
        "messagesTotal": 0,
    },
    "L-empty1": {
        "id": "L-empty1",
        "name": "Old Empty Label",
        "type": "user",
        "messagesTotal": 0,
    },
    "TRASH": {
        "id": "TRASH",
        "name": "TRASH",
        "type": "system",
        "messagesTotal": 0,
    },
}


def _merge_service(
    *,
    label_call_errors: dict[str, Exception] | None = None,
    label_details: dict | None = None,
    pages_by_label_ids: dict | None = None,
) -> FakeService:
    return FakeService(
        labels=list(_LABELS),
        label_details=dict(_DETAILS) if label_details is None else label_details,
        label_call_errors=label_call_errors,
        pages_by_label_ids=pages_by_label_ids
        or {
            ("L-hd-squash",): {
                None: {"messages": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]}
            },
        },
    )


def test_detect_duplicate_pairs_skips_system_labels() -> None:
    groups = merge.detect_duplicate_pairs(_LABELS)
    # Three user pairs; the user "Inbox" does not pair with system INBOX.
    assert [[item["name"] for item in group] for group in groups] == [
        ["Gig-Work", "GigWork"],
        ["Home Depot", "Homedepot"],
        ["Pizza Hut", "Pizzahut"],
    ]


def test_detect_duplicate_pairs_empty() -> None:
    assert (
        merge.detect_duplicate_pairs([{"id": "L1", "name": "Solo", "type": "user"}])
        == []
    )


def test_detect_duplicate_pairs_three_members() -> None:
    labels = [
        {"id": "L1", "name": "Acme", "type": "user"},
        {"id": "L2", "name": "ACME", "type": "user"},
        {"id": "L3", "name": "Acme!", "type": "user"},
    ]
    groups = merge.detect_duplicate_pairs(labels)
    assert len(groups) == 1
    assert [item["name"] for item in groups[0]] == ["ACME", "Acme", "Acme!"]


def test_pick_survivor_canonical_table() -> None:
    assert (
        merge.pick_survivor(["Homedepot", "Home Depot"], {"Homedepot": 3})
        == "Home Depot"
    )
    assert (
        merge.pick_survivor(
            ["Ipsosmysteryshopping", "Ipsos-Mysteryshopping"],
            {"Ipsosmysteryshopping": 1},
        )
        == "Ipsos-Mysteryshopping"
    )
    assert merge.pick_survivor(["Wendys", "Wendy's"], {"Wendys": 0}) == "Wendy's"


def test_pick_survivor_fallback_unknown_pair() -> None:
    # No table entry: the spaced form wins; then the fuller label;
    # then alphabetical, so the choice is deterministic.
    assert (
        merge.pick_survivor(["Acmecorp", "Acme Corp"], {"Acmecorp": 9}) == "Acme Corp"
    )
    assert (
        merge.pick_survivor(["Foo-Bar", "Foobar"], {"Foo-Bar": 1, "Foobar": 4})
        == "Foobar"
    )
    assert merge.pick_survivor(["Beta", "Alpha"], {"Beta": 2, "Alpha": 2}) == "Alpha"


def test_canonical_table_self_consistent() -> None:
    # 33 live pairs plus two derived-brand aliases (Adamandeve,
    # Adamevestores): a typo in the table would silently never match,
    # so the table checks itself. Every survivor is stable — the
    # table maps a spelling to the survivor, never the reverse — and
    # the per-pair derivation tests prove each key matches.
    assert len(CANONICAL_BRAND_NAMES) == 35
    for survivor in CANONICAL_BRAND_NAMES.values():
        assert canonical_brand_name(survivor) == survivor


def test_build_merge_plan() -> None:
    plan = merge.build_merge_plan(_merge_service())
    # One merge (Home Depot); the empty loser Pizzahut is a pure
    # delete, not a merge — there is nothing to move.
    assert plan.merges == [
        merge.MergeOp(
            survivor="Home Depot",
            loser="Homedepot",
            loser_messages=3,
            survivor_messages=5,
        ),
    ]
    # Both-empty pair: pure deletes, no survivor kept.
    assert plan.deletes == [
        merge.MergeDeleteOp(name="Gig-Work"),
        merge.MergeDeleteOp(name="GigWork"),
        merge.MergeDeleteOp(name="Pizzahut"),
    ]
    # Every other empty user label is a pure delete too; the empty
    # system label is named and excluded, never deleted. Solo and
    # Inbox have no detail, so their counts are unknown, never zero.
    assert plan.empty_deletes == [merge.MergeDeleteOp(name="Old Empty Label")]
    assert plan.empty_system_labels == ["TRASH"]
    assert plan.skipped == []
    assert plan.messages_to_move == 3
    assert plan.label_calls == 5
    assert plan.batch_modify_calls == 1
    assert plan.list_pages == 1
    assert plan.delete_count == 4
    # 1 list + 1 list page (5) + 1 batchModify (50) + 5 deletes (25)
    # + 4 empty re-checks (4).
    assert plan.estimated_apply_units == 85


def test_build_merge_plan_skips_group_without_details() -> None:
    details = dict(_DETAILS)
    details["L-hd-squash"] = _http_error(404)
    plan = merge.build_merge_plan(_merge_service(label_details=details))
    # The Home Depot pair is unplannable (unknown count, never zero);
    # the other pairs still plan — as pure deletes here, since their
    # losers hold nothing.
    assert plan.merges == []
    assert [op.name for op in plan.deletes] == [
        "Gig-Work",
        "GigWork",
        "Pizzahut",
    ]
    assert len(plan.skipped) == 1
    assert "Homedepot" in plan.skipped[0]


def test_write_merge_plan_csv(tmp_path: Path) -> None:
    plan = merge.build_merge_plan(_merge_service())
    path = tmp_path / "plan.csv"
    assert merge.write_merge_plan_csv(plan, path) == path
    rows = list(csv.DictReader(path.open(newline="", encoding="utf-8")))
    assert rows == [
        {
            "operation": "merge",
            "survivor": "Home Depot",
            "loser": "Homedepot",
            "messages": "3",
        },
        {
            "operation": "delete",
            "survivor": "",
            "loser": "Gig-Work",
            "messages": "0",
        },
        {
            "operation": "delete",
            "survivor": "",
            "loser": "GigWork",
            "messages": "0",
        },
        {
            "operation": "delete",
            "survivor": "",
            "loser": "Pizzahut",
            "messages": "0",
        },
        {
            "operation": "delete",
            "survivor": "",
            "loser": "Old Empty Label",
            "messages": "0",
        },
    ]


def test_apply_merge_plan_moves_then_deletes() -> None:
    service = _merge_service()
    plan = merge.build_merge_plan(service)
    result = merge.apply_merge_plan(service, plan)
    assert result == merge.MergeResult(merged=1, deleted=4, moved=3, skipped=[])
    # One batchModify: the loser's ids, add survivor, remove loser.
    assert len(service.messages_api.batch_modify_calls) == 1
    body = service.messages_api.batch_modify_calls[0]["body"]
    assert body["ids"] == ["m1", "m2", "m3"]
    assert body["addLabelIds"] == ["L-hd"]
    assert body["removeLabelIds"] == ["L-hd-squash"]
    # The merges delete their loser, then the pair deletes, then the
    # other empty labels — each re-checked still empty first.
    assert service.labels_api.deleted == [
        "L-hd-squash",
        "L-gw2",
        "L-gw1",
        "L-ph-squash",
        "L-empty1",
    ]
    # The list under the loser went by label ID, not a name query.
    assert any(
        call.get("labelIds") == ["L-hd-squash"]
        for call in service.messages_api.list_calls
    )


def test_apply_merge_plan_skips_label_that_gained_mail() -> None:
    """A delete is re-checked live; mail that arrived since the plan
    was built saves the label."""
    service = _merge_service()
    plan = merge.build_merge_plan(service)
    # Mail arrived under "Old Empty Label" after the plan was built.
    service.labels_api.details["L-empty1"] = {
        "id": "L-empty1",
        "name": "Old Empty Label",
        "type": "user",
        "messagesTotal": 5,
    }
    result = merge.apply_merge_plan(service, plan)
    assert result.merged == 1
    assert result.deleted == 3
    assert result.skipped == [
        "delete: no longer empty (5 message(s)): 'Old Empty Label'"
    ]
    assert "L-empty1" not in service.labels_api.deleted


def test_apply_merge_plan_skips_delete_without_count() -> None:
    """A delete whose live detail carries no count is skipped: an
    unknown count is not zero."""
    service = _merge_service()
    plan = merge.build_merge_plan(service)
    service.labels_api.details["L-empty1"] = {
        "id": "L-empty1",
        "name": "Old Empty Label",
        "type": "user",
    }
    result = merge.apply_merge_plan(service, plan)
    assert result.merged == 1
    assert result.deleted == 3
    assert result.skipped == ["delete: no count for 'Old Empty Label'"]
    assert "L-empty1" not in service.labels_api.deleted


def test_apply_merge_plan_skips_missing_label() -> None:
    service = FakeService(labels=[{"id": "L-hd", "name": "Home Depot"}])
    plan = merge.MergePlan(
        merges=[
            merge.MergeOp(
                survivor="Home Depot",
                loser="Homedepot",
                loser_messages=3,
                survivor_messages=5,
            )
        ]
    )
    result = merge.apply_merge_plan(service, plan)
    assert result.merged == 0
    assert result.skipped == ["merge: label not found: 'Homedepot'"]


def test_apply_merge_plan_skips_refused_delete() -> None:
    service = _merge_service(label_call_errors={"delete:L-gw1": _http_error(404)})
    result = merge.apply_merge_plan(service, merge.build_merge_plan(service))
    assert result.deleted == 3
    assert result.merged == 1
    assert len(result.skipped) == 1
    assert "HTTP 404" in result.skipped[0] and "GigWork" in result.skipped[0]
    # The refused delete did not abort the other pairs.
    assert service.labels_api.deleted == [
        "L-hd-squash",
        "L-gw2",
        "L-ph-squash",
        "L-empty1",
    ]


def test_merge_cli_defaults_to_plan_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _merge_service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "merge"])
    assert result.exit_code == 0, result.output
    assert "1 merge(s)" in result.output
    assert (
        "4 delete(s) — 3 duplicate-pair side(s) and 1 other empty label(s)"
        in result.output
    )
    assert "3 message(s) to move" in result.output
    assert "1 empty system label(s) excluded" in result.output
    assert "TRASH" in result.output
    assert "Plan only — re-run with --apply" in result.output
    assert service.labels_api.deleted == []
    assert service.messages_api.batch_modify_calls == []


def test_merge_cli_plan_output_and_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _merge_service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    plan_path = tmp_path / "merge-plan.csv"
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            ["labels", "merge", "--plan-output", str(plan_path), "--apply"],
        )
    assert result.exit_code == 0, result.output
    assert f"Plan written to {plan_path}" in result.output
    assert "3 message(s) moved, 1 label(s) merged, 4 label(s) deleted." in result.output
    assert service.labels_api.deleted == [
        "L-hd-squash",
        "L-gw2",
        "L-gw1",
        "L-ph-squash",
        "L-empty1",
    ]
    rows = list(csv.DictReader(plan_path.open(newline="", encoding="utf-8")))
    assert [row["loser"] for row in rows] == [
        "Homedepot",
        "Gig-Work",
        "GigWork",
        "Pizzahut",
        "Old Empty Label",
    ]


def test_merge_cli_logs_per_pair_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each applied pair logs its own line with both label names.

    Asserted on the log file itself: the CLI callback's ``force=True``
    basicConfig detaches caplog's handler, so caplog cannot see a CLI
    run.
    """
    service = _merge_service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    log_path = tmp_path / "api.log"
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app, ["--log-file", str(log_path), "labels", "merge", "--apply"]
        )
    assert result.exit_code == 0, result.output
    content = log_path.read_text(encoding="utf-8")
    assert "Merged 'Homedepot' (3 message(s)) -> 'Home Depot'" in content
    assert "Deleted label 'Gig-Work'" in content
    assert "Deleted label 'GigWork'" in content
    assert "Deleted label 'Pizzahut'" in content
    assert "Deleted label 'Old Empty Label'" in content


def test_merge_cli_no_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = FakeService(labels=[{"id": "L1", "name": "Solo", "type": "user"}])
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "merge", "--apply"])
    assert result.exit_code == 0, result.output
    assert "no duplicate labels found." in result.output
    assert service.labels_api.deleted == []


def _details_file_entries() -> list[dict[str, object]]:
    """Joined details entries for the fixture labels."""
    return [
        {"id": label_id, "messagesTotal": detail["messagesTotal"]}
        for label_id, detail in _DETAILS.items()
    ]


def test_load_details_file(tmp_path: Path) -> None:
    path = tmp_path / "details.json"
    path.write_text(json.dumps(_details_file_entries()), encoding="utf-8")
    counts = merge.load_details_file(path)
    assert counts is not None
    assert counts["L-hd-squash"] == 3
    assert counts["TRASH"] == 0
    # Missing file or a bad shape is a miss, not an error: the caller
    # falls back to the live fetch.
    assert merge.load_details_file(tmp_path / "missing.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{"id": "L1"}]), encoding="utf-8")
    assert merge.load_details_file(bad) is None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert merge.load_details_file(broken) is None


def test_build_merge_plan_with_explicit_details_file(tmp_path: Path) -> None:
    details_path = tmp_path / "details.json"
    details_path.write_text(json.dumps(_details_file_entries()), encoding="utf-8")
    plan = merge.build_merge_plan(_merge_service(), details_path=details_path)
    assert plan.counts_source == f"details file {details_path}"
    assert len(plan.merges) == 1
    assert plan.delete_count == 4
    # The live fetch was never used: the fake recorded no detail gets.
    service = _merge_service()
    merge.build_merge_plan(service, details_path=details_path)
    assert service.labels_api.get_calls == []


def test_build_merge_plan_with_bad_explicit_details_file(
    tmp_path: Path,
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot read label details"):
        merge.build_merge_plan(_merge_service(), details_path=broken)


def test_build_merge_plan_with_default_details_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    details_dir = tmp_path / "exports" / "labels" / "details"
    details_dir.mkdir(parents=True)
    (details_dir / "joined_label_details.json").write_text(
        json.dumps(_details_file_entries()), encoding="utf-8"
    )
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        plan = merge.build_merge_plan(_merge_service())
    # Separator-normalized: counts_source embeds str(Path), backslashes
    # on Windows.
    assert plan.counts_source.replace("\\", "/").endswith(
        "exports/labels/details/joined_label_details.json"
    )
    assert len(plan.merges) == 1


def test_merge_cli_details_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _merge_service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    details_path = tmp_path / "details.json"
    details_path.write_text(json.dumps(_details_file_entries()), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "merge", "--details", str(details_path)])
    assert result.exit_code == 0, result.output
    assert f"counts from details file {details_path}" in result.output
    assert service.labels_api.get_calls == []


def test_merge_cli_bad_details_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _merge_service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "merge", "--details", str(broken)])
    assert result.exit_code != 0
    assert "Cannot read label details" in result.output
