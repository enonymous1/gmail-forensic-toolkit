"""Filters consolidate --from-xml and cleanup tests.

Fictional fixtures only: invented .example domains, labels and
addresses. No real filter data lives in this file.
"""

from __future__ import annotations

import copy
import csv
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.filters_consolidate as consolidate
from gmail_toolkit.cli import filters as filters_module
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService
from tests.test_filters_consolidate import (
    _LABELS,
    _f,
    _plain,
    _service,
)

runner = CliRunner()

_LABELS_XML = _LABELS + [
    {"id": "L-harbor", "name": "Harbor", "type": "user"},
    {"id": "L-gigspot", "name": "Gigspot", "type": "user"},
]


def _xml_entry(props: list[tuple[str, str]]) -> str:
    """One Atom entry holding the given apps:property pairs."""
    lines = ["  <entry>"]
    for name, value in props:
        lines.append(f'    <apps:property name="{name}" value="{value}"/>')
    lines.append("  </entry>")
    return "\n".join(lines)


def _xml_doc(entries: list[str]) -> str:
    """A Gmail web-UI filter export holding the given entries."""
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:apps="http://schemas.google.com/apps/2006">\n'
        + "\n".join(entries)
        + "\n</feed>\n"
    )


def _xml_filter(
    from_value: str,
    *,
    label: str | None = None,
    archive: bool = True,
    never_spam: bool = False,
    star: bool = False,
    extra_props: list[tuple[str, str]] | None = None,
) -> str:
    """One invented export entry for a single-address filter."""
    props: list[tuple[str, str]] = [("from", from_value)]
    if label is not None:
        props.append(("label", label))
    if archive:
        props.append(("shouldArchive", "true"))
    if never_spam:
        props.append(("shouldNeverSpam", "true"))
    if star:
        props.append(("shouldStar", "true"))
    if extra_props:
        props.extend(extra_props)
    return _xml_entry(props)


def _write_xml(tmp_path: Path, entries: list[str], name: str = "export.xml") -> Path:
    path = tmp_path / name
    path.write_text(_xml_doc(entries), encoding="utf-8")
    return path


def _xml_service(
    live: list[dict],
    *,
    labels: list[dict] | None = None,
) -> FakeService:
    # The fake list returns the same roster every call, so the
    # stabilized loop settles in three calls. The live filters are
    # deep-copied: a test that mutates a live filter's action
    # between the plan and the apply must not pollute the
    # module-level fixtures for later tests.
    return _service(
        copy.deepcopy(live), labels=labels if labels is not None else _LABELS_XML
    )


_ACME_XML = [
    _xml_filter("amy@acme.example", label="Acme"),
    _xml_filter("bob@acme.example", label="Acme"),
]
_ACME_LIVE = [
    _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
    _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
]


def test_xml_grouping_consolidates(tmp_path: Path) -> None:
    xml_path = _write_xml(
        tmp_path,
        _ACME_XML
        + [
            _xml_filter("gail@globex.example", label="Globex", never_spam=True),
            _xml_filter("gus@globex.example", label="Globex"),
        ],
    )
    live = _ACME_LIVE + [
        _f("f-g1", "gail@globex.example", add=["L-globex"], remove=["INBOX", "SPAM"]),
        _f("f-g2", "gus@globex.example", add=["L-globex"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_xml_service(live), xml_path=xml_path)
    assert plan.xml_filters == 4
    assert plan.xml_skipped == 0
    assert plan.seen_filters == 4
    assert plan.stabilized is True
    assert plan.matched_members == 4
    assert plan.unmatched_members == 0
    assert plan.live_not_in_xml == 0
    assert len(plan.consolidatable) == 2
    assert plan.deletes == 4
    assert plan.creates == 2
    assert plan.net_filters == -2
    globex = next(d for d in plan.consolidatable if d.domain == "globex.example")
    assert globex.never_spam is True
    assert globex.gains == ["gus@globex.example gains neverSpam"]
    lines = consolidate.consolidate_plan_summary(plan)
    assert any("from the XML export" in line for line in lines)
    assert any("XML export: 4 filter(s) parsed" in line for line in lines)


def test_xml_label_conflict_blocks_domain(tmp_path: Path) -> None:
    xml_path = _write_xml(
        tmp_path,
        [
            _xml_filter("amy@acme.example", label="Acme"),
            _xml_filter("bob@acme.example", label="Globex"),
        ],
    )
    plan = consolidate.build_consolidate_plan(
        _xml_service(_ACME_LIVE), xml_path=xml_path
    )
    assert plan.consolidatable == []
    assert len(plan.blocked) == 1
    assert "label-conflict" in plan.blocked[0].reason
    assert "Acme" in plan.blocked[0].reason
    assert "Globex" in plan.blocked[0].reason
    assert plan.deletes == 0
    assert plan.creates == 0


def test_xml_extra_criteria_and_or_from_are_untouched(tmp_path: Path) -> None:
    xml_path = _write_xml(
        tmp_path,
        _ACME_XML
        + [
            _xml_filter(
                "sal@acme.example",
                label="Acme",
                extra_props=[("subject", "invoice")],
            ),
            _xml_filter(
                "sue@acme.example",
                label="Acme",
                extra_props=[
                    ("size", "5"),
                    ("sizeOperator", "s_sl"),
                    ("sizeUnit", "s_skb"),
                ],
            ),
            _xml_filter(
                "amy@acme.example OR bob@acme.example",
                label="Acme",
            ),
        ],
    )
    plan = consolidate.build_consolidate_plan(
        _xml_service(_ACME_LIVE), xml_path=xml_path
    )
    assert len(plan.consolidatable) == 1
    assert len(plan.untouched) == 3
    reasons = {item[0]: item[2] for item in plan.untouched}
    assert reasons["imported-0003"] == "extra criteria: subject"
    assert reasons["imported-0004"] == "extra criteria: size, sizeComparison"
    assert reasons["imported-0005"] == "not a single-address from"


def test_xml_size_artefacts_without_a_size_are_ignored(tmp_path: Path) -> None:
    # The web-UI export carries sizeOperator/sizeUnit props with no
    # size value on plain filters; they are export artefacts, not
    # extra criteria.
    xml_path = _write_xml(
        tmp_path,
        [
            _xml_filter(
                "amy@acme.example",
                label="Acme",
                extra_props=[("sizeOperator", "s_sl"), ("sizeUnit", "s_skb")],
            ),
            _xml_filter("bob@acme.example", label="Acme"),
        ],
    )
    plan = consolidate.build_consolidate_plan(
        _xml_service(_ACME_LIVE), xml_path=xml_path
    )
    assert len(plan.consolidatable) == 1
    assert plan.untouched == []


def test_xml_unresolvable_label_blocks_domain(tmp_path: Path) -> None:
    xml_path = _write_xml(
        tmp_path,
        [
            _xml_filter("amy@acme.example", label="Acme"),
            _xml_filter("bob@acme.example", label="NoSuchLabel"),
        ],
    )
    plan = consolidate.build_consolidate_plan(
        _xml_service(_ACME_LIVE), xml_path=xml_path
    )
    assert plan.consolidatable == []
    assert len(plan.blocked) == 1
    assert "NoSuchLabel" in plan.blocked[0].reason


def test_xml_unmatched_member_reported_not_deleted(tmp_path: Path) -> None:
    xml_path = _write_xml(
        tmp_path,
        _ACME_XML + [_xml_filter("cy@acme.example", label="Acme")],
    )
    plan = consolidate.build_consolidate_plan(
        _xml_service(_ACME_LIVE), xml_path=xml_path
    )
    assert len(plan.consolidatable) == 1
    domain = plan.consolidatable[0]
    assert domain.unmatched_froms == ("cy@acme.example",)
    assert plan.unmatched_members == 1
    assert plan.matched_members == 2
    assert plan.deletes == 2
    assert plan.creates == 1
    csv_path = consolidate.write_consolidate_plan_csv(plan, tmp_path / "plan.csv")
    with csv_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert "unmatched" in rows[0]
    assert rows[0]["unmatched"] == "cy@acme.example"
    assert rows[0]["deletes_planned"] == "2"
    service = _xml_service(list(_ACME_LIVE))
    plan = consolidate.build_consolidate_plan(service, xml_path=xml_path)
    result = consolidate.apply_consolidate_plan(service, plan)
    assert result.deleted == 2
    assert result.created == ["acme.example"]


def test_xml_matching_pairs_action_identical_only(tmp_path: Path) -> None:
    # One sender holds two live filters with complementary actions:
    # unlabelled+neverSpam, and labelled+archive. The XML member is
    # labelled+archive, so it must pair with that live filter only —
    # never by from-address alone.
    xml_path = _write_xml(tmp_path, _ACME_XML)
    live = [
        _f("f-x1", "amy@acme.example", remove=["SPAM"]),
        _f("f-x2", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_xml_service(live), xml_path=xml_path)
    assert len(plan.consolidatable) == 1
    domain = plan.consolidatable[0]
    assert [m.filter_id for m in domain.members] == ["f-x2", "f-a2"]
    assert domain.deletable_ids == frozenset({"f-x2", "f-a2"})
    service = _xml_service(list(live))
    plan = consolidate.build_consolidate_plan(service, xml_path=xml_path)
    result = consolidate.apply_consolidate_plan(service, plan)
    assert result.deleted == 2
    remaining = service.settings_api._filters.filters
    assert [entry["id"] for entry in remaining] == ["f-x1", "filter-new-1"]


def test_xml_true_duplicates_pair_in_order(tmp_path: Path) -> None:
    xml_path = _write_xml(
        tmp_path,
        [
            _xml_filter("amy@acme.example", label="Acme"),
            _xml_filter("amy@acme.example", label="Acme"),
            _xml_filter("bob@acme.example", label="Acme"),
        ],
    )
    live = [
        _f("f-d1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-d2", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_xml_service(live), xml_path=xml_path)
    assert len(plan.consolidatable) == 1
    domain = plan.consolidatable[0]
    assert [m.filter_id for m in domain.members] == ["f-d1", "f-d2", "f-a2"]
    assert plan.deletes == 3


def test_xml_hidden_label_conflict_is_the_regression(tmp_path: Path) -> None:
    # The 2.66.0 defect: the partial live list shows only the
    # Harbor-labelled filters, so a live-list plan consolidates the
    # domain as Harbor — while the complete XML export shows a
    # Gigspot-labelled filter at the same domain. The XML plan must
    # skip with a label conflict.
    xml_path = _write_xml(
        tmp_path,
        [
            _xml_filter("ana@harbor.example", label="Harbor"),
            _xml_filter("ben@harbor.example", label="Harbor"),
            _xml_filter("cy@harbor.example", label="Gigspot"),
        ],
    )
    live = [
        _f("f-h1", "ana@harbor.example", add=["L-harbor"], remove=["INBOX"]),
        _f("f-h2", "ben@harbor.example", add=["L-harbor"], remove=["INBOX"]),
    ]
    xml_plan = consolidate.build_consolidate_plan(_xml_service(live), xml_path=xml_path)
    assert xml_plan.consolidatable == []
    assert len(xml_plan.blocked) == 1
    assert "label-conflict" in xml_plan.blocked[0].reason
    assert "Harbor" in xml_plan.blocked[0].reason
    assert "Gigspot" in xml_plan.blocked[0].reason
    live_plan = consolidate.build_consolidate_plan(_xml_service(live))
    assert len(live_plan.consolidatable) == 1
    assert live_plan.consolidatable[0].label_name == "Harbor"


def test_xml_live_filters_not_in_roster_are_counted(tmp_path: Path) -> None:
    xml_path = _write_xml(tmp_path, _ACME_XML)
    live = _ACME_LIVE + [
        _f("f-n1", "ned@newco.example", add=["L-globex"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_xml_service(live), xml_path=xml_path)
    assert plan.live_not_in_xml == 1
    assert len(plan.consolidatable) == 1
    service = _xml_service(list(live))
    plan = consolidate.build_consolidate_plan(service, xml_path=xml_path)
    result = consolidate.apply_consolidate_plan(service, plan)
    assert result.deleted == 2
    remaining = service.settings_api._filters.filters
    assert any(entry["id"] == "f-n1" for entry in remaining)


def _cleanup_service() -> FakeService:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-ad", "acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    return _service(filters)


def test_cleanup_covered_stragglers_deleted() -> None:
    plan = consolidate.build_consolidate_plan(_cleanup_service())
    assert plan.consolidatable == []
    assert len(plan.cleanup_domains) == 1
    domain = plan.cleanup_domains[0]
    assert domain.status == "cleanup"
    assert domain.deletable_ids == frozenset({"f-a1", "f-a2"})
    assert plan.deletes == 2
    assert plan.creates == 0
    assert plan.net_filters == -2
    lines = consolidate.consolidate_plan_summary(plan)
    assert any("1 domain(s) to clean up" in line for line in lines)


def test_cleanup_apply_deletes_stragglers_not_domain_filter() -> None:
    service = _cleanup_service()
    plan = consolidate.build_consolidate_plan(service)
    result = consolidate.apply_consolidate_plan(service, plan)
    assert result.created == []
    assert result.deleted == 2
    assert result.skipped == []
    assert result.failed == []
    assert service.settings_api._filters.created == []
    remaining = service.settings_api._filters.filters
    assert [entry["id"] for entry in remaining] == ["f-ad"]
    ops = service.settings_api._filters.ops
    assert ops == [("delete", "f-a1"), ("delete", "f-a2")]


def test_cleanup_different_label_straggler_kept() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f("f-a2", "bob@acme.example", add=["L-globex"], remove=["INBOX"]),
        _f("f-ad", "acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert len(plan.cleanup_domains) == 1
    domain = plan.cleanup_domains[0]
    assert domain.deletable_ids == frozenset({"f-a1"})
    assert "bob@acme.example" in domain.reason
    assert "Globex" in domain.reason
    assert plan.deletes == 1
    assert plan.creates == 0


def test_cleanup_nothing_deletable_is_a_skip() -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-globex"], remove=["INBOX"]),
        _f("f-ad", "acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert plan.cleanup_domains == []
    assert plan.consolidatable == []
    assert len(plan.blocked) == 1
    assert "domain filter exists" in plan.blocked[0].reason
    assert "straggler(s) kept" in plan.blocked[0].reason
    assert plan.deletes == 0


def test_cleanup_extra_criteria_straggler_is_untouched(tmp_path: Path) -> None:
    filters = [
        _f("f-a1", "amy@acme.example", add=["L-acme"], remove=["INBOX"]),
        _f(
            "f-s",
            "sal@acme.example",
            add=["L-acme"],
            remove=["INBOX"],
            extra_criteria={"subject": "invoice"},
        ),
        _f("f-ad", "acme.example", add=["L-acme"], remove=["INBOX"]),
    ]
    plan = consolidate.build_consolidate_plan(_service(filters))
    assert len(plan.cleanup_domains) == 1
    assert plan.cleanup_domains[0].deletable_ids == frozenset({"f-a1"})
    # The extra-criteria straggler is untouched, and so is the
    # bare-domain filter itself (it is never deleted, only listed).
    assert len(plan.untouched) == 2
    reasons = {item[0]: item[2] for item in plan.untouched}
    assert reasons["f-s"] == "extra criteria: subject"
    assert reasons["f-ad"] == "not a single-address from"
    service = _service(list(filters))
    plan = consolidate.build_consolidate_plan(service)
    result = consolidate.apply_consolidate_plan(service, plan)
    assert result.deleted == 1
    remaining = service.settings_api._filters.filters
    assert {entry["id"] for entry in remaining} == {"f-s", "f-ad"}


def test_cleanup_csv_row(tmp_path: Path) -> None:
    plan = consolidate.build_consolidate_plan(_cleanup_service())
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
    row = rows[0]
    assert row["status"] == "cleanup"
    assert row["replacement_from"] == ""
    assert row["label"] == "Acme"
    assert row["deletes_planned"] == "2"
    assert row["creates_planned"] == "0"


def test_apply_xml_recompute_skips_changed_action(tmp_path: Path) -> None:
    xml_path = _write_xml(tmp_path, _ACME_XML)
    service = _xml_service(list(_ACME_LIVE))
    plan = consolidate.build_consolidate_plan(service, xml_path=xml_path)
    assert len(plan.consolidatable) == 1
    # A member's action changes live between the plan and the apply.
    live_entry = service.settings_api._filters.filters[0]
    live_entry["action"]["removeLabelIds"] = ["INBOX", "SPAM"]
    result = consolidate.apply_consolidate_plan(service, plan)
    assert result.created == []
    assert result.deleted == 0
    assert len(result.skipped) == 1
    assert "acme.example" in result.skipped[0]
    assert "no longer matches the plan" in result.skipped[0]


def test_apply_xml_recompute_skips_changed_export(tmp_path: Path) -> None:
    xml_path = _write_xml(tmp_path, _ACME_XML)
    service = _xml_service(list(_ACME_LIVE))
    plan = consolidate.build_consolidate_plan(service, xml_path=xml_path)
    assert len(plan.consolidatable) == 1
    # The export file is replaced with one missing a member.
    xml_path.write_text(
        _xml_doc([_xml_filter("amy@acme.example", label="Acme")]),
        encoding="utf-8",
    )
    result = consolidate.apply_consolidate_plan(service, plan)
    assert result.created == []
    assert result.deleted == 0
    assert len(result.skipped) == 1
    assert "acme.example" in result.skipped[0]


def test_cli_from_xml_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xml_path = _write_xml(tmp_path, _ACME_XML)
    service = _xml_service(list(_ACME_LIVE))
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    output = tmp_path / "consolidate-plan.csv"
    result = runner.invoke(
        app,
        [
            "filters",
            "consolidate",
            "--from-xml",
            str(xml_path),
            "--plan-output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    assert service.settings_api._filters.deleted == []
    assert service.settings_api._filters.created == []
    assert "from the XML export" in _plain(result.output)
    assert "XML export: 2 filter(s) parsed" in _plain(result.output)
    assert "Plan only" in result.output
    assert output.is_file()
    with output.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert "unmatched" in rows[0]
    assert rows[0]["status"] == "consolidate"


def test_cli_from_xml_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xml_path = _write_xml(tmp_path, _ACME_XML)
    service = _xml_service(list(_ACME_LIVE))
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    result = runner.invoke(
        app,
        ["filters", "consolidate", "--from-xml", str(xml_path), "--apply"],
    )
    assert result.exit_code == 0, result.output
    assert "1 replacement(s) created, 2 old filter(s) deleted." in result.output


def test_cli_from_xml_missing_file(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _xml_service(list(_ACME_LIVE))
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    result = runner.invoke(
        app, ["filters", "consolidate", "--from-xml", "no-such-export.xml"]
    )
    assert result.exit_code == 2, result.output
    assert "not found" in _plain(result.output)
    assert service.settings_api._filters.deleted == []
    assert service.settings_api._filters.created == []


def test_cli_from_xml_bad_xml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = tmp_path / "bad.xml"
    bad.write_text("this is not an XML export\n", encoding="utf-8")
    service = _xml_service(list(_ACME_LIVE))
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    result = runner.invoke(app, ["filters", "consolidate", "--from-xml", str(bad)])
    assert result.exit_code == 2, result.output
    assert "cannot plan" in _plain(result.output)


def test_cli_apply_without_from_xml_is_live_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _xml_service(list(_ACME_LIVE))
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    result = runner.invoke(app, ["filters", "consolidate"])
    assert result.exit_code == 0, result.output
    assert "from the live filter list" in _plain(result.output)
    assert "XML export" not in _plain(result.output)
