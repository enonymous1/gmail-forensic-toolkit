"""Filters consolidate tests: grouping, gains, skips, apply order."""

from __future__ import annotations

import csv
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from googleapiclient.errors import HttpError
from typer.testing import CliRunner

import gmail_toolkit.filters_consolidate as consolidate
from gmail_toolkit.cli import filters as filters_module
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI colour codes from CLI output."""
    return _ANSI_RE.sub("", text)


def _http_error(status: int, reason: str) -> HttpError:
    content = (
        b'{"error": {"errors": [{"reason": "'
        + reason.encode("ascii")
        + b'"}], "code": '
        + str(status).encode("ascii")
        + b"}}"
    )
    return HttpError(SimpleNamespace(status=status, reason="error"), content)


# Fictional labels and filters. The domains are invented (.example);
# the grouping rules are the real ones.
_LABELS = [
    {"id": "L-acme", "name": "Acme", "type": "user"},
    {"id": "L-globex", "name": "Globex", "type": "user"},
    {"id": "L-veterans", "name": "Veterans United", "type": "user"},
    {"id": "L-veterans2", "name": "Veteransunited", "type": "user"},
    {"id": "L-trend", "name": "TrendSource", "type": "user"},
    {"id": "INBOX", "name": "INBOX", "type": "system"},
]


def _f(
    filter_id: str,
    from_value: str,
    *,
    add: list[str] | None = None,
    remove: list[str] | None = None,
    extra_criteria: dict | None = None,
    forward_to: str | None = None,
) -> dict:
    criteria = {"from": from_value}
    if extra_criteria:
        criteria.update(extra_criteria)
    action: dict = {}
    if add:
        action["addLabelIds"] = add
    if remove:
        action["removeLabelIds"] = remove
    if forward_to is not None:
        action["forwardTo"] = forward_to
    return {"id": filter_id, "criteria": criteria, "action": action}


def _service(
    filters: list[dict] | None = None,
    *,
    labels: list[dict] | None = None,
    filter_list_responses: list[list[dict]] | None = None,
    filter_call_errors: dict | None = None,
) -> FakeService:
    return FakeService(
        filters=filters or [],
        labels=labels if labels is not None else _LABELS,
        filter_list_responses=filter_list_responses,
        filter_call_errors=filter_call_errors,
    )


_ACME_TWO = [
    _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
    _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
]


def test_groups_same_domain_same_action() -> None:
    plan = consolidate.build_consolidate_plan(_service(_ACME_TWO))
    assert plan.seen_filters == 2
    assert plan.list_calls == 3
    assert plan.stabilized is True
    assert len(plan.consolidatable) == 1
    domain = plan.consolidatable[0]
    assert domain.domain == "acme.example"
    assert domain.label_id == "L-acme"
    assert domain.label_name == "Acme"
    assert domain.archive is True
    assert domain.never_spam is False
    assert domain.gains == []
    assert domain.replacement_body() == {
        "criteria": {"from": "acme.example"},
        "action": {"addLabelIds": ["L-acme"], "removeLabelIds": ["INBOX"]},
    }
    assert plan.deletes == 2
    assert plan.creates == 1
    assert plan.net_filters == -1
    assert plan.untouched == []


def test_never_spam_union_and_gains_listed() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX", "SPAM"]),
        _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert len(plan.consolidatable) == 1
    domain = plan.consolidatable[0]
    assert domain.never_spam is True
    assert domain.gains == ["bob@acme.example gains neverSpam"]
    assert domain.replacement_body()["action"]["removeLabelIds"] == [
        "INBOX",
        "SPAM",
    ]


def test_label_gain_listed() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-a2", "cy@acme.example", remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert len(plan.consolidatable) == 1
    domain = plan.consolidatable[0]
    assert domain.label_name == "Acme"
    assert domain.gains == ["cy@acme.example gains label Acme"]


def test_label_conflict_skips_domain() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-globex"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert plan.consolidatable == []
    assert len(plan.blocked) == 1
    assert plan.blocked[0].domain == "acme.example"
    assert plan.blocked[0].status == "skip"
    assert "label-conflict" in plan.blocked[0].reason
    assert "Acme" in plan.blocked[0].reason
    assert "Globex" in plan.blocked[0].reason
    assert plan.deletes == 0
    assert plan.creates == 0


def test_normalized_equivalent_labels_do_not_conflict() -> None:
    filters = [
        _f("f-v1", "ann@veterans.example", add=["L-veterans"], remove=["INBOX"]),
        _f("f-v2", "ben@veterans.example", add=["L-veterans2"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert len(plan.consolidatable) == 1
    assert plan.consolidatable[0].label_name == "Veterans United"


def test_extra_criteria_and_bad_from_are_untouched() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f(
            "f-s",
            "sal@acme.example",
            add=["L-acme"],
            remove=["INBOX"],
            extra_criteria={"subject": "invoice"},
        ),
        _f("f-q", "x@y.example", extra_criteria={"query": "list:Acme"}),
        _f("f-or", "amy@acme.example OR bob@acme.example", add=["L-acme"]),
    ]
    # Drop the from key from the query filter: it is a list: filter.
    filters[3] = {"id": "f-q", "criteria": {"query": "list:Acme"}, "action": {}}
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert len(plan.consolidatable) == 1
    assert len(plan.untouched) == 3
    reasons = {item[0]: item[2] for item in plan.untouched}
    assert reasons["f-s"] == "extra criteria: subject"
    assert reasons["f-q"] == "no from criteria"
    assert reasons["f-or"] == "not a single-address from"


def test_single_member_domain_is_skipped() -> None:
    filters = [_f("f-g1", "gail@globex.example", add=["L-globex"], remove=["INBOX"])]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert plan.consolidatable == []
    assert len(plan.blocked) == 1
    assert "single filter" in plan.blocked[0].reason


def test_existing_domain_filter_cleans_up_stragglers() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-ad", "acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert plan.consolidatable == []
    assert len(plan.cleanup_domains) == 1
    domain = plan.cleanup_domains[0]
    assert domain.status == "cleanup"
    assert domain.deletable_ids == frozenset({"f-a1", "f-a2"})
    assert plan.deletes == 2
    assert plan.creates == 0


def test_star_variance_blocks_domain() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme", "STARRED"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert plan.consolidatable == []
    assert "star differs" in plan.blocked[0].reason


def test_unanimous_star_is_carried_over() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme", "STARRED"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-acme", "STARRED"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert len(plan.consolidatable) == 1
    assert plan.consolidatable[0].star is True
    body = plan.consolidatable[0].replacement_body()
    assert "STARRED" in body["action"]["addLabelIds"]


def test_unrepresentable_action_blocks_domain() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme", "TRASH"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert plan.consolidatable == []
    assert "TRASH" in plan.blocked[0].reason


def test_forwarding_difference_blocks_domain() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f(
            "f-a2",
            "bob@acme.example",
            add=["L-acme"],
            remove=["INBOX"],
            forward_to="other@example.com",
        ),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert plan.consolidatable == []
    assert "forwarding differs" in plan.blocked[0].reason


def test_stabilization_loop_growing_then_stable() -> None:
    f1, f2 = _ACME_TWO
    responses = [[f1], [f1, f2], [f1, f2], [f1, f2]]
    plan = consolidate.build_consolidate_plan(_service(filter_list_responses=responses))
    assert plan.seen_filters == 2
    assert plan.list_calls == 4
    assert plan.stabilized is True
    assert len(plan.consolidatable) == 1


def test_stabilization_loop_caps_without_stabilizing() -> None:
    f1, f2 = _ACME_TWO
    responses = [[f1], [f1, f2]] * 6
    plan = consolidate.build_consolidate_plan(_service(filter_list_responses=responses))
    assert plan.list_calls == 10
    assert plan.stabilized is False
    assert plan.seen_filters == 2


def test_quota_estimate() -> None:
    plan = consolidate.build_consolidate_plan(_service(_ACME_TWO))
    assert plan.list_calls == 3
    assert plan.estimated_apply_units == 3 + 1 + 5 * 2 + 5 * 1 + 5 * 1


def test_plan_csv_columns(tmp_path: Path) -> None:
    filters = _ACME_TWO + [
        _f("f-g1", "gail@globex.example", add=["L-globex"], remove=["INBOX"]),
        _f("f-g2", "gus@globex.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    path = consolidate.write_consolidate_plan_csv(plan, tmp_path / "plan.csv")
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert list(rows[0]) == [
        "domain",
        "replacement_from",
        "label",
        "archive",
        "never_spam",
        "members",
        "member_froms",
        "gains",
        "unmatched",
        "status",
        "reason",
        "deletes_planned",
        "creates_planned",
    ]
    by_domain = {row["domain"]: row for row in rows}
    acme = by_domain["acme.example"]
    assert acme["status"] == "consolidate"
    assert acme["replacement_from"] == "acme.example"
    assert acme["label"] == "Acme"
    assert acme["archive"] == "true"
    assert acme["never_spam"] == "false"
    assert acme["members"] == "2"
    assert acme["member_froms"] == "amy@acme.example; bob@acme.example"
    assert acme["gains"] == ""
    assert acme["deletes_planned"] == "2"
    assert acme["creates_planned"] == "1"
    globex = by_domain["globex.example"]
    assert globex["status"] == "skip"
    assert "label-conflict" in globex["reason"]
    assert globex["deletes_planned"] == "0"
    assert globex["creates_planned"] == "0"
    assert globex["replacement_from"] == ""


def _two_domain_service() -> FakeService:
    filters = _ACME_TWO + [
        _f("f-g1", "gail@globex.example", add=["L-globex"], remove=["INBOX"]),
        _f("f-g2", "gus@globex.example", add=["L-globex"], remove=["INBOX"]),
    ]
    return _service(filters)


def test_apply_deletes_then_creates_per_domain_in_order() -> None:
    service = _two_domain_service()
    plan = consolidate.build_consolidate_plan(service)
    result = consolidate.apply_consolidate_plan(service, plan)
    assert result.created == ["acme.example", "globex.example"]
    assert result.deleted == 4
    assert result.skipped == []
    assert result.failed == []
    ops = service.settings_api._filters.ops
    assert ops == [
        ("delete", "f-a1"),
        ("delete", "f-a2"),
        (
            "create",
            {
                "criteria": {"from": "acme.example"},
                "action": {"addLabelIds": ["L-acme"], "removeLabelIds": ["INBOX"]},
            },
        ),
        ("delete", "f-g1"),
        ("delete", "f-g2"),
        (
            "create",
            {
                "criteria": {"from": "globex.example"},
                "action": {"addLabelIds": ["L-globex"], "removeLabelIds": ["INBOX"]},
            },
        ),
    ]
    # The live list now holds exactly the two replacements.
    remaining = service.settings_api._filters.filters
    assert [entry["criteria"]["from"] for entry in remaining] == [
        "acme.example",
        "globex.example",
    ]


def test_apply_recompute_skips_changed_domain() -> None:
    service = _two_domain_service()
    plan = consolidate.build_consolidate_plan(service)
    # A third acme filter arrives between the plan and the apply.
    service.settings_api._filters.filters.append(
        _f("f-a3", "ann@acme.example", add=["L-acme"], remove=["INBOX"])
    )
    result = consolidate.apply_consolidate_plan(service, plan)
    assert result.created == ["globex.example"]
    assert result.deleted == 2
    assert len(result.skipped) == 1
    assert "acme.example" in result.skipped[0]
    assert "no longer matches the plan" in result.skipped[0]


def test_cli_plan_only_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _two_domain_service()
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    output = tmp_path / "plans" / "consolidate-plan.csv"
    result = runner.invoke(
        app, ["filters", "consolidate", "--plan-output", str(output)]
    )
    assert result.exit_code == 0, result.output
    assert service.settings_api._filters.deleted == []
    assert service.settings_api._filters.created == []
    assert "Plan only" in result.output
    assert "2 domain(s) to consolidate" in _plain(result.output)
    assert output.is_file()


def test_cli_apply_success_and_log_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _two_domain_service()
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    log_file = tmp_path / "apply.log"
    result = runner.invoke(
        app,
        [
            "--log-file",
            str(log_file),
            "filters",
            "consolidate",
            "--apply",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "2 replacement(s) created, 4 old filter(s) deleted." in result.output
    assert "Consolidated acme.example" in log_file.read_text(encoding="utf-8")


def test_cli_apply_delete_failure_continues_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _two_domain_service()
    service.settings_api._filters.call_errors["delete:f-a1"] = _http_error(
        404, "notFound"
    )
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    result = runner.invoke(app, ["filters", "consolidate", "--apply"])
    assert result.exit_code == 1, result.output
    # The replacement was still created for acme.example.
    created_froms = [
        body["criteria"]["from"] for body in service.settings_api._filters.created
    ]
    assert created_froms == ["acme.example", "globex.example"]
    assert "1 skipped:" in result.output
    assert "delete: HTTP 404" in result.output


def test_cli_apply_create_failure_reports_unlabeled_inbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(
        _ACME_TWO,
        filter_call_errors={"create:acme.example": _http_error(400, "invalid")},
    )
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    result = runner.invoke(app, ["filters", "consolidate", "--apply"])
    assert result.exit_code == 1, result.output
    assert service.settings_api._filters.deleted == ["f-a1", "f-a2"]
    assert service.settings_api._filters.created == []
    assert "1 failed:" in result.output
    assert "inbox unlabeled" in result.output


def test_cli_apply_verify_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(
        _ACME_TWO,
        filter_call_errors={"get:filter-new-1": _http_error(404, "notFound")},
    )
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    result = runner.invoke(app, ["filters", "consolidate", "--apply"])
    assert result.exit_code == 1, result.output
    assert service.settings_api._filters.created != []
    assert "verify:" in result.output


def test_cli_apply_blocked_domain_does_not_fail_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    filters = _ACME_TWO + [
        _f("f-g1", "gail@globex.example", add=["L-globex"], remove=["INBOX"]),
        _f("f-g2", "gus@globex.example", add=["L-acme"], remove=["INBOX"]),
    ]
    service = _service(filters)
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    result = runner.invoke(app, ["filters", "consolidate", "--apply"])
    assert result.exit_code == 0, result.output
    assert service.settings_api._filters.created != []
    assert "label-conflict" in result.output
