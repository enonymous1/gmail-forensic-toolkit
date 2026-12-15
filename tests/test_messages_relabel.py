"""Messages relabel tests: the plan, the dry run, and the apply."""

from __future__ import annotations

import base64
import csv
import logging
import re
import sqlite3
from pathlib import Path

import pytest
from _pytest.logging import LogCaptureFixture
from googleapiclient.errors import HttpError
from typer.testing import CliRunner

import gmail_toolkit.messages_relabel as relabel
from gmail_toolkit import gmail_api
from gmail_toolkit.cli.main import app
from gmail_toolkit.gmail_api import QuotaLimiter
from tests.conftest import FakeService, make_payload
from tests.test_gmail_api import (
    _FakeClock,
    _http_error,
    _http_error_with_reason,
)

runner = CliRunner()

# Raw-output assertions must strip ANSI first: in colour mode the
# usage errors carry escape codes that split the message text.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


# A small review folder: Brand A has one label to remove (rename —
# excluded from relabelling, its messages already carry the brand).
# Brand B has two delete labels (two senders, one brand). Brand C
# has one delete label and no brand to create. The shared address
# is claimed by two brands (conflict), and the Retail row carries
# no sender address (unaddressable).
_REMOVE = [
    ("A", "A News <a@example.com>", "10"),
    ("B", "B One <b1@example.com>", "600"),
    ("B", "B Two <b2@example.com>", "5"),
    ("C", "C News <c@example.com>", "3"),
    ("D", "Shared <shared@example.com>", "7"),
    ("E", "Shared <shared@example.com>", "2"),
    ("F", "Retail/#Target", "4"),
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


def _live_labels() -> list[dict[str, str]]:
    return [
        {"id": "L-B", "name": "B"},
        {"id": "INBOX", "name": "INBOX"},
        {"id": "CATEGORY_PROMOTIONS", "name": "CATEGORY_PROMOTIONS"},
    ]


def _pages() -> dict[str, dict[str | None, dict]]:
    return {
        "from:b1@example.com": {None: {"messages": [{"id": "m1"}, {"id": "m2"}]}},
        "from:b2@example.com": {None: {"messages": [{"id": "m3"}]}},
        "from:c@example.com": {None: {"messages": []}},
    }


def _fake_service(**kwargs) -> FakeService:
    return FakeService(labels=_live_labels(), pages_by_query=_pages(), **kwargs)


def test_build_relabel_plan(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(_review_dir(tmp_path), tmp_path)
    # Rename brand A is excluded; B's two senders and C are in.
    assert [(op.sender, op.brand, op.messages) for op in plan.senders] == [
        ("b1@example.com", "B", 600),
        ("b2@example.com", "B", 5),
        ("c@example.com", "C", 3),
    ]
    assert plan.conflicts == ["shared@example.com: conflicting brands D, E — skipped"]
    assert plan.unaddressable_rows == 1
    assert plan.unaddressable_messages == 4
    assert plan.messages == 608
    # b1: 2 list + 1 modify; b2, c: 1 + 1 each; archive lists: 3.
    assert plan.estimated_calls == 10
    assert plan.estimated_units == 4 * 5 + 3 * 50 + 3 * 5


def test_build_relabel_plan_missing_csv(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        relabel.build_relabel_plan(tmp_path / "no-such-dir", tmp_path)


def test_build_relabel_plan_no_archive_check(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    assert plan.estimated_calls == 7


def test_write_plan_csv(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(_review_dir(tmp_path), tmp_path)
    path = relabel.write_plan_csv(plan, tmp_path / "plan.csv")
    rows = list(csv.DictReader(path.open(newline="", encoding="utf-8")))
    assert rows == [
        {
            "sender": "b1@example.com",
            "brand": "B",
            "messages": "600",
            "list_calls": "2",
            "modify_calls": "1",
        },
        {
            "sender": "b2@example.com",
            "brand": "B",
            "messages": "5",
            "list_calls": "1",
            "modify_calls": "1",
        },
        {
            "sender": "c@example.com",
            "brand": "C",
            "messages": "3",
            "list_calls": "1",
            "modify_calls": "1",
        },
    ]


def test_plan_summary_names_conflicts_and_unaddressable(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(_review_dir(tmp_path), tmp_path)
    summary = "\n".join(relabel.plan_summary(plan))
    assert "3 sender(s)" in summary
    assert "608 message(s)" in summary
    assert "conflicting brands D, E" in summary
    assert "1 sub-label row(s) (4 messages)" in summary
    assert "takeout-time estimates" in summary


def test_plan_summary_warns_about_inbox_removal(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, remove_labels=("INBOX",)
    )
    summary = "\n".join(relabel.plan_summary(plan))
    assert "also removing from every message labelled: INBOX" in summary
    assert "takes the message out of the inbox" in summary


def _index_db(tmp_path: Path, rows: list[tuple[str, int]]) -> Path:
    exports = tmp_path / "exports"
    exports.mkdir()
    db_path = exports / "index.db"
    connection = sqlite3.connect(db_path)
    connection.execute("CREATE TABLE messages (sender TEXT, date_utc INTEGER)")
    connection.executemany("INSERT INTO messages VALUES (?, ?)", rows)
    connection.commit()
    connection.close()
    return exports


def test_order_senders_newest_first(tmp_path: Path) -> None:
    exports = _index_db(
        tmp_path,
        [("b1@example.com", 100), ("b2@example.com", 300)],
    )
    senders = [
        relabel.SenderOp("b1@example.com", "B", 600),
        relabel.SenderOp("b2@example.com", "B", 5),
        relabel.SenderOp("c@example.com", "C", 3),
    ]
    ordered = relabel._order_senders(senders, exports)
    assert [op.sender for op in ordered] == [
        "b2@example.com",
        "b1@example.com",
        "c@example.com",
    ]


def test_order_senders_without_index_keeps_plan_order(tmp_path: Path) -> None:
    senders = [
        relabel.SenderOp("b1@example.com", "B", 600),
        relabel.SenderOp("b2@example.com", "B", 5),
    ]
    assert relabel._order_senders(senders, tmp_path) == senders


def test_archive_cutoff_prefers_explicit_date(tmp_path: Path) -> None:
    assert relabel._archive_cutoff(tmp_path, "2026-11-09") == "2026/11/09"


def test_archive_cutoff_from_index(tmp_path: Path) -> None:
    # Noon UTC, so the date is the same in any US timezone.
    exports = _index_db(tmp_path, [("a@example.com", 1762862400)])
    assert relabel._archive_cutoff(exports, None) == "2025/11/11"


def test_archive_cutoff_none_without_index_or_date(tmp_path: Path) -> None:
    assert relabel._archive_cutoff(tmp_path, None) is None


def test_apply_relabel_labels_senders(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    service = _fake_service()
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    # b1 (2) + b2 (1) labelled; c has no live messages.
    assert result.senders == 3
    assert result.labeled == 3
    assert result.created == 1  # brand C did not exist live
    assert service.labels_api.created == [
        {
            "name": "C",
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
        }
    ]
    modify_calls = service.messages_api.batch_modify_calls
    assert [call["body"]["addLabelIds"] for call in modify_calls] == [
        ["L-B"],
        ["L-B"],
    ]
    assert [call["body"]["ids"] for call in modify_calls] == [["m1", "m2"], ["m3"]]
    assert all(call["body"]["removeLabelIds"] == [] for call in modify_calls)
    assert any(
        "c@example.com" in note and "no live messages" in note
        for note in result.skipped
    )


def test_apply_relabel_reuses_case_variant_brand_label(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    # Live "b", plan brand "B": Gmail treats the names as one label.
    service = FakeService(
        labels=[
            {"id": "L-b", "name": "b"},
            {"id": "INBOX", "name": "INBOX"},
        ],
        pages_by_query=_pages(),
    )
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.labeled == 3
    assert result.created == 1  # only C; B reused as "b"
    assert service.labels_api.created == [
        {
            "name": "C",
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
        }
    ]
    modify_calls = service.messages_api.batch_modify_calls
    assert [call["body"]["addLabelIds"] for call in modify_calls] == [
        ["L-b"],
        ["L-b"],
    ]


def test_apply_relabel_reuses_separator_variant_brand_label(
    tmp_path: Path,
) -> None:
    # Live "Vendetta Online" (space) is the same label as the plan's
    # "Vendetta-Online" (hyphen): the 2026-11-12 full run skipped
    # this sender on a create 409 because the lookup only casefolded.
    review = tmp_path / "brand-label-review"
    review.mkdir()
    with (review / "labels-to-remove.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(["brand", "label", "messages", "reason"])
        writer.writerow(
            [
                "Vendetta-Online",
                "Vendetta Online <noreply@vendetta-online.com>",
                "5",
                "per-sender label",
            ]
        )
    with (review / "labels-to-create.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(["brand"])
        # Vendetta-Online is NOT in the create set (the recommendation
        # kept the live "Vendetta Online" label), so the remove row
        # is a delete row and the sender is in the relabel plan.
    plan = relabel.build_relabel_plan(review, tmp_path, archive_check=False)
    service = FakeService(
        labels=[{"id": "L-V", "name": "Vendetta Online"}],
        pages_by_query={
            "from:noreply@vendetta-online.com": {
                None: {"messages": [{"id": "m1"}, {"id": "m2"}]}
            }
        },
    )
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.created == 0
    assert result.labeled == 2
    assert result.skipped == []
    assert service.labels_api.created == []


def test_apply_relabel_create_409_relists_and_reuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    # The label appears between the run's list and the create — the
    # race the 409 path exists for.
    lists = iter(
        [
            [],
            [{"id": "L-B", "name": "B"}],
        ]
    )
    monkeypatch.setattr(relabel, "list_labels", lambda service: next(lists))
    service = _fake_service(label_call_errors={"create:B": _http_error(409)})
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.labeled == 3
    assert result.created == 1  # only C; B reused after the 409
    assert not any("brand label HTTP 409" in note for note in result.skipped)


def test_apply_relabel_create_409_skips_sender(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    # B is absent live and the create conflicts: both B senders are
    # skipped, the run continues, C is still created.
    service = FakeService(
        labels=[{"id": "INBOX", "name": "INBOX"}],
        pages_by_query=_pages(),
        label_call_errors={"create:B": _http_error(409)},
    )
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.labeled == 0
    assert result.created == 1
    assert any(
        "b1@example.com" in note and "brand label HTTP 409" in note
        for note in result.skipped
    )
    assert any(
        "b2@example.com" in note and "brand label HTTP 409" in note
        for note in result.skipped
    )


def test_apply_relabel_list_rate_limit_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    # The live full-run abort: the first list for a sender 403s on
    # quota, and the run died because 403 was never retried. The
    # quota retry waits a full minute in production; this test
    # proves the retry, not the wait.
    monkeypatch.setattr(gmail_api, "_QUOTA_RETRY_DELAY_SECONDS", 0.0)
    service = _fake_service(
        list_fail_once={
            "from:b1@example.com": _http_error_with_reason(403, "rateLimitExceeded")
        }
    )
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.senders == 3
    assert result.labeled == 3
    assert result.skipped == ["sender 'c@example.com': no live messages"]


def test_apply_relabel_paces_under_a_small_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    clock = _FakeClock()
    limiter = QuotaLimiter(60, burst=55, clock=clock.time, sleep=clock.sleep)
    monkeypatch.setattr(gmail_api, "_QUOTA_LIMITER", limiter)
    service = _fake_service()
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.labeled == 3
    assert result.created == 1
    # labels.list (1) + b1 list (5) leaves 49 of the 55-token burst,
    # so b1's modify (50) waits 1s for refill; then b2's list (5s),
    # b2's modify (50s), c's create (5s) and c's list (5s) each wait
    # for their tokens at 1 unit/sec.
    assert clock.slept == [1.0, 5.0, 50.0, 5.0, 5.0]


def test_apply_relabel_skips_failed_list(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    service = _fake_service(list_errors={"from:b2@example.com": _http_error(400)})
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.labeled == 2  # only b1
    assert result.senders == 2  # b1 labelled, c no messages; b2 skipped
    assert any(
        "b2@example.com" in note and "list HTTP 400" in note for note in result.skipped
    )


def test_apply_relabel_skips_failed_modify(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    service = _fake_service(batch_modify_errors={"m1": _http_error(400)})
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.labeled == 1  # b1's chunk failed, b2 still labelled
    assert any(
        "b1@example.com" in note and "batchModify HTTP 400" in note
        for note in result.skipped
    )


def test_apply_relabel_failed_modify_other_status_aborts(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_check=False
    )
    service = _fake_service(batch_modify_errors={"m1": _http_error(500)})
    with pytest.raises(HttpError):
        relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)


def test_apply_relabel_removes_labels(
    tmp_path: Path, caplog: LogCaptureFixture
) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path),
        tmp_path,
        remove_labels=("INBOX", "CATEGORY_PROMOTIONS"),
        archive_check=False,
    )
    service = _fake_service()
    caplog.set_level(logging.INFO, logger="gmail_toolkit.messages_relabel")
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.labeled == 3
    assert any(
        "Labeled 2 message(s) from 'b1@example.com' -> 'B', "
        "removed INBOX, CATEGORY_PROMOTIONS" in record.message
        for record in caplog.records
    )
    for call in service.messages_api.batch_modify_calls:
        assert call["body"]["removeLabelIds"] == [
            "INBOX",
            "CATEGORY_PROMOTIONS",
        ]


def test_apply_relabel_never_removes_the_brand_label(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path),
        tmp_path,
        remove_labels=("B",),
        archive_check=False,
    )
    service = _fake_service()
    relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    for call in service.messages_api.batch_modify_calls:
        assert call["body"]["removeLabelIds"] == []


def test_apply_relabel_unknown_remove_label_skipped(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path),
        tmp_path,
        remove_labels=("NoSuchLabel",),
        archive_check=False,
    )
    service = _fake_service()
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.labeled == 3
    assert any("NoSuchLabel" in note for note in result.skipped)


def _raw_b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def test_apply_relabel_archive_check(tmp_path: Path, caplog: LogCaptureFixture) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_since="2026-11-09"
    )
    raw = b"From: B One <b1@example.com>\nSubject: New since Takeout\n\nBody here.\n"
    pages = _pages()
    pages["from:b1@example.com after:2026/11/09"] = {None: {"messages": [{"id": "m9"}]}}
    pages["from:b2@example.com after:2026/11/09"] = {None: {"messages": []}}
    pages["from:c@example.com after:2026/11/09"] = {None: {"messages": []}}
    service = FakeService(
        labels=_live_labels(),
        pages_by_query=pages,
        messages={
            "m9": make_payload(
                message_id="m9",
                rfc_message_id="<m9@example.com>",
                subject="New since Takeout",
                sender="B One <b1@example.com>",
            )
        },
        raw_messages={"m9": _raw_b64(raw)},
    )
    exports = tmp_path / "exports"
    caplog.set_level(logging.INFO, logger="gmail_toolkit.messages_relabel")
    result = relabel.apply_relabel_plan(
        service, plan, exports_dir=exports, save_eml=True
    )
    assert result.labeled == 3
    assert result.archived == 1
    assert any(
        "Archive check: 1 recent message(s) for 'b1@example.com'" in record.message
        for record in caplog.records
    )
    reports = list(exports.rglob("*.md"))
    assert len(reports) == 1
    assert list(exports.rglob("*.eml")) != []


def test_apply_relabel_archive_check_failure_does_not_abort(
    tmp_path: Path, caplog: LogCaptureFixture
) -> None:
    plan = relabel.build_relabel_plan(
        _review_dir(tmp_path), tmp_path, archive_since="2026-11-09"
    )
    raw = b"From: B One <b1@example.com>\nSubject: New since Takeout\n\nBody here.\n"
    pages = _pages()
    pages["from:b1@example.com after:2026/11/09"] = {None: {"messages": [{"id": "m9"}]}}
    pages["from:b2@example.com after:2026/11/09"] = {None: {"messages": []}}
    pages["from:c@example.com after:2026/11/09"] = {None: {"messages": []}}
    service = FakeService(
        labels=_live_labels(),
        pages_by_query=pages,
        messages={
            "m9": make_payload(
                message_id="m9",
                rfc_message_id="<m9@example.com>",
                subject="New since Takeout",
                sender="B One <b1@example.com>",
            )
        },
        raw_messages={"m9": _raw_b64(raw)},
        get_errors={"m9": _http_error(429)},
    )
    exports = tmp_path / "exports"
    result = relabel.apply_relabel_plan(
        service, plan, exports_dir=exports, save_eml=True
    )
    # The labelling stands; only the archive check is skipped.
    assert result.labeled == 3
    assert result.archived == 0
    assert any(
        "b1@example.com" in note and "archive check HTTP 429" in note
        for note in result.skipped
    )
    # The log names the message that refused, with the error.
    assert any(
        "Batch fetch failed for message 'm9'" in record.message
        for record in caplog.records
    )


def test_apply_relabel_archive_check_no_cutoff(tmp_path: Path) -> None:
    plan = relabel.build_relabel_plan(_review_dir(tmp_path), tmp_path)
    service = _fake_service()
    result = relabel.apply_relabel_plan(service, plan, exports_dir=tmp_path)
    assert result.labeled == 3
    assert result.archived == 0
    assert any("archive check skipped" in note for note in result.skipped)


def test_relabel_dry_run_makes_no_api_calls(monkeypatch, tmp_path: Path) -> None:
    from gmail_toolkit.cli import messages as messages_module

    service = _fake_service()
    monkeypatch.setattr(messages_module, "get_gmail_service", lambda: service)
    review = _review_dir(tmp_path)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app, ["messages", "relabel", "--review-dir", str(review), "--dry-run"]
        )
    assert result.exit_code == 0, result.output
    assert "3 sender(s)" in result.output
    assert "Dry run — no API calls were made." in result.output
    assert service.messages_api.list_calls == []
    assert service.messages_api.batch_modify_calls == []


def test_relabel_sender_option(monkeypatch, tmp_path: Path) -> None:
    from gmail_toolkit.cli import messages as messages_module

    service = _fake_service()
    monkeypatch.setattr(messages_module, "get_gmail_service", lambda: service)
    review = _review_dir(tmp_path)
    plan_path = tmp_path / "plan.csv"
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            [
                "messages",
                "relabel",
                "--review-dir",
                str(review),
                "--sender",
                "b2@example.com",
                "--no-archive-check",
                "--plan-output",
                str(plan_path),
            ],
        )
    assert result.exit_code == 0, result.output
    assert "1 sender(s), 1 message(s) labelled" in result.output
    rows = list(csv.DictReader(plan_path.open(newline="", encoding="utf-8")))
    assert [row["sender"] for row in rows] == ["b2@example.com"]


def test_relabel_unknown_sender_is_a_usage_error(monkeypatch, tmp_path: Path) -> None:
    review = _review_dir(tmp_path)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            [
                "messages",
                "relabel",
                "--review-dir",
                str(review),
                "--sender",
                "nobody@example.com",
            ],
        )
    assert result.exit_code != 0
    assert "sender not in the plan" in _strip_ansi(result.output)


def test_relabel_bad_archive_since_is_a_usage_error(
    monkeypatch, tmp_path: Path
) -> None:
    review = _review_dir(tmp_path)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            [
                "messages",
                "relabel",
                "--review-dir",
                str(review),
                "--archive-since",
                "yesterday",
                "--dry-run",
            ],
        )
    assert result.exit_code != 0
    assert "--archive-since must be a date" in _strip_ansi(result.output)
