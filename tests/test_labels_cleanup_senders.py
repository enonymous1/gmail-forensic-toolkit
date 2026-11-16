"""Labels cleanup-senders tests: detection, re-derivation, plan, apply."""

from __future__ import annotations

import csv
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.labels_cleanup_senders as cleanup_senders
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService, make_payload

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI colour codes from CLI output."""
    return _ANSI_RE.sub("", text)


# Fictional oddballs and their messages. The senders are invented;
# the derivation rules are the real ones (domain -> title-cased
# first label, generic domains -> Individual, canonical pins).
_LABELS = [
    {"id": "L-blizzard", "name": "Blizzard", "type": "user"},
    {"id": "L-trendsource", "name": "TrendSource", "type": "user"},
    {"id": "L-acme", "name": "Acme", "type": "user"},
    {"id": "L-individual", "name": "Individual", "type": "user"},
    {
        "id": "L-blizz",
        "name": 'Games/"Blizzard Entertainment, Inc" <noreply@em.blizzard.com>',
        "type": "user",
    },
    {
        "id": "L-split",
        "name": '"Mixed Sender" <mixed@example.com>',
        "type": "user",
    },
    {
        "id": "L-trend",
        "name": (
            'Gig-Work/"brandon.diaz@trendsource.com" <brandon.diaz@trendsource.com>'
        ),
        "type": "user",
    },
    {
        "id": "L-new",
        "name": '"New Brand" <hello@newbrand.example>',
        "type": "user",
    },
    {
        "id": "L-new2",
        "name": '"Other New" <hi@newbrand.example>',
        "type": "user",
    },
    {
        "id": "L-empty",
        "name": '"Empty Sender" <empty@example.com>',
        "type": "user",
    },
    {
        "id": "L-trashy",
        "name": '"Trashy" <x@trash.example>',
        "type": "user",
    },
    {"id": "L-unquoted", "name": "Mary <mary@example.com>", "type": "user"},
    {"id": "L-plain", "name": "Plain Label", "type": "user"},
    {"id": "INBOX", "name": "INBOX", "type": "system"},
    {"id": "TRASH", "name": "TRASH", "type": "system"},
]

# message id -> sender. m3/m4 split one oddball across two brands.
_SENDERS = {
    "m1": "Blizzard Entertainment <noreply@em.blizzard.com>",
    "m2": "Blizzard Support <support@blizzard.com>",
    "m3": "Acme Corp <mail@acme.example>",
    "m4": "A Person <someone@gmail.com>",
    "m5": "brandon.diaz@trendsource.com",
    "m6": "New Brand <hello@newbrand.example>",
    "m7": "Other New <hi@newbrand.example>",
    "m8": "Trashy <x@trash.example>",
}

_PAGES_BY_LABEL = {
    ("L-blizz",): {None: {"messages": [{"id": "m1"}, {"id": "m2"}]}},
    ("L-split",): {None: {"messages": [{"id": "m3"}, {"id": "m4"}]}},
    ("L-trend",): {None: {"messages": [{"id": "m5"}]}},
    ("L-new",): {None: {"messages": [{"id": "m6"}]}},
    ("L-new2",): {None: {"messages": [{"id": "m7"}]}},
    ("L-empty",): {None: {"messages": []}},
    ("L-trashy",): {None: {"messages": [{"id": "m8"}]}},
}


def _service(
    *,
    labels: list[dict] | None = None,
    label_details: dict | None = None,
    pages_by_label_ids: dict | None = None,
    messages: dict | None = None,
    get_errors: dict | None = None,
) -> FakeService:
    # The service's label details simulate the post-move state: a
    # labels.get on an oddball after its messages moved reads empty
    # (messagesTotal 0), so the delete proceeds.
    if label_details is None:
        label_details = {
            label["id"]: {"id": label["id"], "messagesTotal": 0} for label in _LABELS
        }
    if messages is None:
        messages = {
            mid: make_payload(message_id=mid, sender=sender)
            for mid, sender in _SENDERS.items()
        }
    return FakeService(
        # Deep-copy the label dicts: an apply that creates labels
        # appends to the list, and sharing _LABELS across tests
        # would let one test's apply leak into the next test.
        labels=[dict(item) for item in (labels if labels is not None else _LABELS)],
        label_details=label_details,
        messages=messages,
        pages_by_label_ids=pages_by_label_ids or _PAGES_BY_LABEL,
        get_errors=get_errors,
    )


def _exports(tmp_path: Path) -> Path:
    """An exports dir with folders for Blizzard and Individual only."""
    root = tmp_path / "exports"
    (root / "Blizzard").mkdir(parents=True, exist_ok=True)
    (root / "Individual").mkdir(parents=True, exist_ok=True)
    return root


def _plan(
    tmp_path: Path, service: FakeService | None = None
) -> cleanup_senders.CleanupSendersPlan:
    return cleanup_senders.build_cleanup_senders_plan(
        service or _service(), exports_dir=_exports(tmp_path)
    )


def test_detection_yields_quoted_oddballs_only(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    # Groups sort by (label, brand): '"' (0x22) sorts before 'G',
    # so the top-level oddballs come before the nested ones.
    assert [(g.label, g.target_brand, g.target_label) for g in plan.groups] == [
        ('"Mixed Sender" <mixed@example.com>', "Acme", "Acme"),
        ('"Mixed Sender" <mixed@example.com>', "Individual", "Individual"),
        ('"New Brand" <hello@newbrand.example>', "Newbrand", "Newbrand"),
        ('"Other New" <hi@newbrand.example>', "Newbrand", "Newbrand"),
        (
            'Games/"Blizzard Entertainment, Inc" <noreply@em.blizzard.com>',
            "Blizzard",
            "Blizzard",
        ),
        (
            'Gig-Work/"brandon.diaz@trendsource.com" <brandon.diaz@trendsource.com>',
            "Trendsource",
            "TrendSource",
        ),
    ]
    # The empty oddball is a pure delete; the system-collision
    # group is skipped; the unquoted sender is not an oddball.
    assert plan.empty_deletes == ['"Empty Sender" <empty@example.com>']
    assert len(plan.skipped) == 1
    assert "Trash" in plan.skipped[0] and "system label" in plan.skipped[0]
    assert plan.messages_total == 7
    assert plan.distinct_brands == 5
    assert plan.new_labels == ["Newbrand"]


def test_is_sender_label_requires_quoted_display() -> None:
    assert cleanup_senders.is_sender_label('"Sweet, Becky" <a@example.com>')
    assert cleanup_senders.is_sender_label('Billing/"Acme Corp" <mail@acme.example>')
    # Unquoted sender labels are a different population: not oddballs.
    assert not cleanup_senders.is_sender_label("Mary <mary@example.com>")
    assert not cleanup_senders.is_sender_label("Plain Label")
    assert not cleanup_senders.is_sender_label("Games/~Steam~")


def test_trendsource_lands_on_existing_label_without_create(
    tmp_path: Path,
) -> None:
    plan = _plan(tmp_path)
    trend = [g for g in plan.groups if g.target_brand == "Trendsource"][0]
    assert trend.target_label == "TrendSource"
    assert trend.target_label_id == "L-trendsource"
    assert trend.target_is_new is False
    assert trend.messages == ("m5",)


def test_plan_csv_columns_and_contents(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    out = tmp_path / "plan.csv"
    cleanup_senders.write_cleanup_senders_plan_csv(plan, out)
    with out.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [set(row) for row in rows] == [
        {
            "label",
            "target_brand",
            "target_label",
            "target_is_new",
            "target_has_folder",
            "messages",
        }
    ] * len(rows)
    by_key = {(row["label"], row["target_brand"]): row for row in rows}
    blizzard = by_key[
        (
            'Games/"Blizzard Entertainment, Inc" <noreply@em.blizzard.com>',
            "Blizzard",
        )
    ]
    assert blizzard == {
        "label": 'Games/"Blizzard Entertainment, Inc" <noreply@em.blizzard.com>',
        "target_brand": "Blizzard",
        "target_label": "Blizzard",
        "target_is_new": "false",
        "target_has_folder": "true",
        "messages": "2",
    }
    # The split oddball has one row per brand; the new brand has
    # no folder and is marked new.
    newbrand = by_key[('"New Brand" <hello@newbrand.example>', "Newbrand")]
    assert newbrand["target_is_new"] == "true"
    assert newbrand["target_has_folder"] == "false"
    assert newbrand["messages"] == "1"


def test_quota_estimate() -> None:
    plan = cleanup_senders.CleanupSendersPlan(
        groups=[
            cleanup_senders.CleanupSenderGroup(
                label='Billing/"Acme Corp" <mail@acme.example>',
                label_id="L-nest",
                target_brand="Acme",
                target_label="Acme",
                target_label_id="L-acme",
                target_is_new=False,
                target_has_folder=True,
                messages=tuple(f"m{i}" for i in range(1500)),
            ),
            cleanup_senders.CleanupSenderGroup(
                label='"New Brand" <hello@newbrand.example>',
                label_id="L-new",
                target_brand="Newbrand",
                target_label="Newbrand",
                target_label_id=None,
                target_is_new=True,
                target_has_folder=False,
                messages=("m1500",),
            ),
        ],
        empty_deletes=[],
    )
    # 1 re-list + 4 list pages (3 for 1500/500, 1 for 1/500) * 5
    # + 1501 metadata fetches * 5 + 3 batchModify * 50 + 1 create
    # * 5 + 2 deletes * 5 + 2 empty re-checks = 7693.
    assert plan.estimated_apply_units == 7693
    lines = cleanup_senders.cleanup_senders_plan_summary(plan)
    assert any("estimated apply cost: 7,693 quota units" in line for line in lines)


def test_cli_plan_only_makes_no_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    exports = _exports(tmp_path)
    result = runner.invoke(
        app,
        ["labels", "cleanup-senders", "--exports-dir", str(exports)],
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "6 group(s) across 5 oddball(s)" in output
    assert "5 brand(s), 1 new label(s) to create" in output
    assert "7 message(s) to move" in output
    assert "-> Blizzard (brand Blizzard)" in output
    assert "-> TrendSource (brand Trendsource)" in output
    assert "-> Newbrand (brand Newbrand) [new label], no folder" in output
    assert "1 empty oddball(s) to delete" in output
    assert "quota units" in output
    assert "Plan only — re-run with --apply to execute it." in output
    assert service.messages_api.batch_modify_calls == []
    assert service.labels_api.created == []
    assert service.labels_api.deleted == []


def test_cli_apply_moves_creates_once_and_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service()
    monkeypatch.setattr("gmail_toolkit.cli.labels.get_gmail_service", lambda: service)
    exports = _exports(tmp_path)
    result = runner.invoke(
        app,
        ["labels", "cleanup-senders", "--exports-dir", str(exports), "--apply"],
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "7 message(s) moved onto 5 brand label(s)" in output
    assert "1 new label(s) created" in output
    assert "6 label(s) deleted." in output
    # Newbrand was created once, although two oddballs derive it.
    assert [c["name"] for c in service.labels_api.created] == ["Newbrand"]
    assert sorted(service.labels_api.deleted) == [
        "L-blizz",
        "L-empty",
        "L-new",
        "L-new2",
        "L-split",
        "L-trend",
    ]
    # The Blizzard move adds the existing Blizzard label and
    # removes the oddball; the TrendSource move lands on the
    # existing TrendSource label (no second Trendsource label).
    by_ids = {
        tuple(call["body"]["ids"]): call["body"]
        for call in service.messages_api.batch_modify_calls
    }
    assert by_ids[("m1", "m2")] == {
        "ids": ["m1", "m2"],
        "addLabelIds": ["L-blizzard"],
        "removeLabelIds": ["L-blizz"],
    }
    assert by_ids[("m5",)] == {
        "ids": ["m5"],
        "addLabelIds": ["L-trendsource"],
        "removeLabelIds": ["L-trend"],
    }
    # The split oddball moved each message to its own brand.
    assert by_ids[("m3",)]["addLabelIds"] == ["L-acme"]
    assert by_ids[("m4",)]["addLabelIds"] == ["L-individual"]
    # The system-collision skip was reviewed in the plan, not an
    # apply failure — the run exits 0 with 1 plan skip noted.
    assert "1 skipped:" in output


def test_apply_skips_vanished_oddball(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    # The apply-time service no longer carries the Blizzard
    # oddball: it vanished since the plan, so its move is skipped.
    gone = [label for label in _LABELS if label["id"] != "L-blizz"]
    service = _service(labels=gone)
    result = cleanup_senders.apply_cleanup_senders_plan(
        service, plan, exports_dir=_exports(tmp_path)
    )
    assert result.moved == 5
    assert result.deleted == 5
    assert len(result.skipped) == 1
    assert "no longer has the planned derivation" in result.skipped[0]
    assert "L-blizz" not in service.labels_api.deleted


def test_apply_skips_oddball_whose_derivation_changed(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    # At apply time the split oddball gained a message from a
    # different sender: the derivation changed, so it is skipped.
    messages = {
        mid: make_payload(message_id=mid, sender=sender)
        for mid, sender in _SENDERS.items()
    }
    messages["m9"] = make_payload(
        message_id="m9", sender="Someone Else <else@other.example>"
    )
    pages = dict(_PAGES_BY_LABEL)
    pages[("L-split",)] = {
        None: {"messages": [{"id": "m3"}, {"id": "m4"}, {"id": "m9"}]}
    }
    service = _service(pages_by_label_ids=pages, messages=messages)
    result = cleanup_senders.apply_cleanup_senders_plan(
        service, plan, exports_dir=_exports(tmp_path)
    )
    assert result.moved == 5
    assert len(result.skipped) == 1
    assert "no longer has the planned derivation" in result.skipped[0]
    assert "L-split" not in service.labels_api.deleted


def test_apply_does_not_delete_non_empty_label_after_move(
    tmp_path: Path,
) -> None:
    plan = _plan(tmp_path)
    # The move runs, but the empty re-check still sees messages:
    # the label must NOT be deleted.
    details = {
        label["id"]: {"id": label["id"], "messagesTotal": 0} for label in _LABELS
    }
    details["L-blizz"] = {"id": "L-blizz", "messagesTotal": 2}
    service = _service(label_details=details)
    result = cleanup_senders.apply_cleanup_senders_plan(
        service, plan, exports_dir=_exports(tmp_path)
    )
    assert service.messages_api.batch_modify_calls != []
    assert "L-blizz" not in service.labels_api.deleted
    assert result.deleted == 5
    assert len(result.skipped) == 1
    assert "still holds 2 message(s)" in result.skipped[0]
    assert "NOT deleted" in result.skipped[0]


def test_plan_skips_oddball_when_fetch_fails(tmp_path: Path) -> None:
    from googleapiclient.errors import HttpError

    def _http_error(status: int) -> HttpError:
        class _Resp:
            def __init__(self, status: int) -> None:
                self.status = status
                self.reason = "error"

        return HttpError(_Resp(status), b"{}")

    # The batch metadata fetch for the split oddball's messages
    # fails with a 404: that oddball is skipped at plan time, the
    # rest of the plan still builds.
    service = _service(get_errors={"m3": _http_error(404), "m4": _http_error(404)})
    plan = cleanup_senders.build_cleanup_senders_plan(
        service, exports_dir=_exports(tmp_path)
    )
    assert [g.label for g in plan.groups] == [
        '"New Brand" <hello@newbrand.example>',
        '"Other New" <hi@newbrand.example>',
        'Games/"Blizzard Entertainment, Inc" <noreply@em.blizzard.com>',
        'Gig-Work/"brandon.diaz@trendsource.com" <brandon.diaz@trendsource.com>',
    ]
    assert len(plan.skipped) == 2  # the fetch failure + the Trash collision
    assert any("404" in note for note in plan.skipped)
    assert plan.messages_total == 5
