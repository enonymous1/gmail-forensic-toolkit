"""Offline tests for the folded-in label inventory and Calendar export."""

from __future__ import annotations

import csv
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from googleapiclient.errors import HttpError
from typer.testing import CliRunner

from gmail_toolkit import auth, calendar_api, index_db
from gmail_toolkit.cli import calendar as calendar_module
from gmail_toolkit.cli import labels as labels_module
from gmail_toolkit.cli.main import app
from gmail_toolkit.gmail_api import (
    fetch_label_details,
    get_label,
    list_labels,
)
from gmail_toolkit.paths import ensure_directory
from tests.conftest import FakeCalendarService, FakeService
from tests.test_index import _make_report

runner = CliRunner()

# Rich splits flag/refusal text with ANSI codes under colour, so
# raw-output assertions on them must strip ANSI first (see
# test_index.py, which has its own copy).
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _http_error(status: int) -> HttpError:
    return HttpError(SimpleNamespace(status=status, reason="error"), b"error")


_LABELS = [
    {"id": "INBOX", "name": "INBOX", "type": "system"},
    {"id": "Label_1", "name": "Archive-Brands/Example", "type": "user"},
]

_DETAILS = {
    "INBOX": {
        "id": "INBOX",
        "name": "INBOX",
        "type": "system",
        "messagesTotal": 42,
        "messagesUnread": 3,
    },
    "Label_1": {
        "id": "Label_1",
        "name": "Archive-Brands/Example",
        "type": "user",
        "messagesTotal": 7,
        "messagesUnread": 0,
        "color": {"backgroundColor": "#fff", "textColor": "#000"},
    },
}


def _label_service() -> FakeService:
    return FakeService(labels=_LABELS, label_details=dict(_DETAILS))


def test_list_labels_and_get_label():
    service = _label_service()
    assert list_labels(service) == _LABELS
    assert get_label(service, "Label_1") == _DETAILS["Label_1"]
    assert service.labels_api.get_calls == ["Label_1"]


def test_fetch_label_details_skips_failed_label():
    service = FakeService(
        labels=_LABELS,
        label_details={"INBOX": _DETAILS["INBOX"], "Label_1": _http_error(404)},
    )
    assert fetch_label_details(service, _LABELS) == [_DETAILS["INBOX"]]


def test_labels_inventory_writes_json(monkeypatch, tmp_path):
    monkeypatch.setattr(labels_module, "get_gmail_service", lambda: _label_service())
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "inventory"])
    assert result.exit_code == 0, result.output
    assert "Archive-Brands/Example" in result.output
    saved = json.loads(
        (tmp_path / "derived" / "labels" / "labels.json").read_text(encoding="utf-8")
    )
    assert saved == _LABELS


def test_labels_details_writes_per_label_and_joined(monkeypatch, tmp_path):
    service = FakeService(
        labels=_LABELS,
        label_details={"INBOX": _DETAILS["INBOX"], "Label_1": _http_error(404)},
    )
    monkeypatch.setattr(labels_module, "get_gmail_service", lambda: service)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "details"])
    assert result.exit_code == 0, result.output
    assert "1 skipped" in result.output
    details_dir = tmp_path / "derived" / "labels" / "details"
    assert (
        json.loads((details_dir / "INBOX.json").read_text(encoding="utf-8"))
        == (_DETAILS["INBOX"])
    )
    assert not (details_dir / "Label_1.json").exists()
    joined = json.loads(
        (details_dir / "joined_label_details.json").read_text(encoding="utf-8")
    )
    assert joined == [_DETAILS["INBOX"]]


def test_labels_inventory_writes_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(labels_module, "get_gmail_service", lambda: _label_service())
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "inventory"])
    assert result.exit_code == 0, result.output
    labels_dir = tmp_path / "derived" / "labels"
    saved = json.loads((labels_dir / "labels.json").read_text(encoding="utf-8"))
    assert saved == _LABELS
    snapshots = list((labels_dir / "snapshots").iterdir())
    assert len(snapshots) == 1
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}-\d{6}", snapshots[0].name)
    snap = json.loads((snapshots[0] / "labels.json").read_text(encoding="utf-8"))
    assert snap == _LABELS
    assert "Snapshot:" in result.output


def test_labels_details_writes_snapshot(monkeypatch, tmp_path):
    service = FakeService(
        labels=_LABELS,
        label_details={"INBOX": _DETAILS["INBOX"], "Label_1": _http_error(404)},
    )
    monkeypatch.setattr(labels_module, "get_gmail_service", lambda: service)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "details"])
    assert result.exit_code == 0, result.output
    details_dir = tmp_path / "derived" / "labels" / "details"
    assert (details_dir / "INBOX.json").is_file()
    snapshots = list((tmp_path / "derived" / "labels" / "snapshots").iterdir())
    assert len(snapshots) == 1
    snap_details = snapshots[0] / "details"
    assert (
        json.loads((snap_details / "INBOX.json").read_text(encoding="utf-8"))
        == _DETAILS["INBOX"]
    )
    assert not (snap_details / "Label_1.json").exists()
    assert json.loads(
        (snap_details / "joined_label_details.json").read_text(encoding="utf-8")
    ) == [_DETAILS["INBOX"]]
    assert "Snapshot:" in result.output


def test_labels_inventory_logs_saved_path(monkeypatch, tmp_path):
    monkeypatch.setenv("GMAIL_AUTO_LOG", "1")
    monkeypatch.setattr(labels_module, "get_gmail_service", lambda: _label_service())
    monkeypatch.setattr(sys, "argv", ["gmail-toolkit", "labels", "inventory"])
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["labels", "inventory"])
    assert result.exit_code == 0, result.output
    logs_dir = tmp_path / "logs" / "labels" / "inventory"
    files = list(logs_dir.iterdir())
    assert len(files) == 1
    content = files[0].read_text(encoding="utf-8")
    assert "Label inventory saved to" in content
    assert "labels.json" in content
    # Separator-normalized: Windows prints logs\labels\inventory\...
    assert "Logging to logs/labels/inventory/" in result.output.replace("\\", "/")


def test_labels_from_takeout_writes_snapshot(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    root.mkdir()
    result = runner.invoke(app, ["labels", "from-takeout", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    assert (
        json.loads(
            (tmp_path / "derived" / "labels" / "labels.json").read_text(
                encoding="utf-8"
            )
        )
        == []
    )
    snapshots = list((tmp_path / "derived" / "labels" / "snapshots").iterdir())
    assert len(snapshots) == 1
    assert json.loads((snapshots[0] / "labels.json").read_text(encoding="utf-8")) == []
    assert "Snapshot:" in result.output


def test_list_calendars(fake_calendar_service):
    calendars = calendar_api.list_calendars(fake_calendar_service)
    assert [calendar["id"] for calendar in calendars] == [
        "primary",
        "team@example.com",
    ]


def test_list_events_pages_and_truncates(fake_calendar_service):
    events = calendar_api.list_events(fake_calendar_service, "primary")
    assert [event["summary"] for event in events] == [
        "Fictional Standup",
        "All-day Fictional Holiday",
    ]
    assert (
        calendar_api.list_events(fake_calendar_service, "primary", max_results=1)[0][
            "summary"
        ]
        == "Fictional Standup"
    )
    assert (
        calendar_api.list_events(fake_calendar_service, "primary", max_results=0) == []
    )


def test_list_upcoming_events_bounds_from_now(fake_calendar_service):
    calendar_api.list_upcoming_events(fake_calendar_service, "primary", 1)
    call = fake_calendar_service.events_api.list_calls[-1]
    assert call["calendarId"] == "primary"
    assert call["singleEvents"] is True
    # A parseable RFC 3339 timestamp: the bound is "now", not the past.
    assert datetime.fromisoformat(call["timeMin"])


def test_event_row_handles_all_day_and_missing_fields():
    row = calendar_api.event_row(
        {"summary": "All-day Fictional Holiday", "start": {"date": "2026-10-29"}}
    )
    assert row["Start Time"] == "2026-10-29"
    assert row["End Time"] == ""
    assert row["Attendees"] == ""
    assert row["Creator Email"] == ""


def test_event_row_flattens_full_event(fake_calendar_service):
    event = calendar_api.list_events(fake_calendar_service, "primary")[0]
    row = calendar_api.event_row(event)
    assert row["Event Name"] == "Fictional Standup"
    assert row["Start Time"] == "2026-10-28T09:00:00-04:00"
    assert row["Attendees"] == "attendee@example.com"
    assert row["Creator Email"] == "organizer@example.com"


def test_calendar_command_writes_calendars_csv(
    monkeypatch, tmp_path, fake_calendar_service
):
    monkeypatch.setattr(
        calendar_module, "get_calendar_service", lambda: fake_calendar_service
    )
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["calendar", "calendars"])
    assert result.exit_code == 0, result.output
    rows = list(
        csv.DictReader(
            (tmp_path / "exports" / "calendar" / "calendars.csv").open(
                newline="", encoding="utf-8"
            )
        )
    )
    assert rows == [
        {"Calendar Name": "Fictional Calendar", "Calendar ID": "primary"},
        {"Calendar Name": "Team Calendar", "Calendar ID": "team@example.com"},
    ]


def test_calendar_upcoming_writes_events_csv(
    monkeypatch, tmp_path, fake_calendar_service
):
    monkeypatch.setattr(
        calendar_module, "get_calendar_service", lambda: fake_calendar_service
    )
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["calendar", "upcoming", "--max-results", "1"])
    assert result.exit_code == 0, result.output
    rows = list(
        csv.DictReader(
            (
                tmp_path / "exports" / "calendar" / "events" / "primary" / "events.csv"
            ).open(newline="", encoding="utf-8")
        )
    )
    assert rows == [
        {
            "Event Name": "Fictional Standup",
            "Start Time": "2026-10-28T09:00:00-04:00",
            "End Time": "2026-10-28T09:30:00-04:00",
            "Description": "Daily sync",
        }
    ]


def test_calendar_upcoming_derives_output_from_calendar_id(
    monkeypatch, tmp_path, fake_calendar_service
):
    # Regression: the output path used to hardcode "primary" no matter
    # which calendar was requested.
    monkeypatch.setattr(
        calendar_module, "get_calendar_service", lambda: fake_calendar_service
    )
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            [
                "calendar",
                "upcoming",
                "--calendar-id",
                "team@example.com",
                "--max-results",
                "1",
            ],
        )
    assert result.exit_code == 0, result.output
    team_csv = (
        tmp_path / "exports" / "calendar" / "events" / "team@example.com" / "events.csv"
    )
    assert team_csv.exists()
    assert not (tmp_path / "exports" / "calendar" / "events" / "primary").exists()


def test_calendar_events_all_writes_one_csv_per_calendar(
    monkeypatch, tmp_path, fake_calendar_service
):
    monkeypatch.setattr(
        calendar_module, "get_calendar_service", lambda: fake_calendar_service
    )
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["calendar", "events", "--all"])
    assert result.exit_code == 0, result.output
    base = tmp_path / "exports" / "calendar" / "events"
    assert (base / "primary" / "events.csv").exists()
    assert (base / "team@example.com" / "events.csv").exists()


def test_get_calendar_service_missing_client_secrets_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(
        auth,
        "credential_paths",
        lambda *args, **kwargs: (tmp_path / "c.json", tmp_path / "t.json"),
    )
    try:
        auth.get_calendar_service()
    except FileNotFoundError as exc:
        assert "Missing client secrets" in str(exc)
    else:
        raise AssertionError("expected FileNotFoundError")


def test_calendar_service_with_no_events_writes_header_only(monkeypatch, tmp_path):
    empty = FakeCalendarService(
        calendars=[{"id": "primary", "summary": "Empty Calendar"}],
        event_pages={None: {"items": []}},
    )
    monkeypatch.setattr(calendar_module, "get_calendar_service", lambda: empty)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["calendar", "events"])
    assert result.exit_code == 0, result.output
    rows = list(
        csv.DictReader(
            (
                tmp_path / "exports" / "calendar" / "events" / "primary" / "events.csv"
            ).open(newline="", encoding="utf-8")
        )
    )
    assert rows == []


def _labeled_reports(tmp_path: Path) -> Path:
    """Five reports with Takeout labels, for the from-takeout tests."""
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Example" / "sender_at_example_com")
    label_sets = [
        ["INBOX", "Work"],
        ["SENT", "Work", "Receipts"],
        ["INBOX", "Work"],
        ["SENT", "Work", "Receipts"],
        ["INBOX", "Work"],
    ]
    for i, labelids in enumerate(label_sets):
        (sender_dir / f"2026-07-21_1000_Report{i:04d}.md").write_text(
            _make_report(
                sender="Fictional Sender <sender@example.com>",
                subject=f"Report {i:04d}",
                date=datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
                brand="Example",
                body_plain=f"body {i}",
                message_id=f"prog-{i}",
                labelids=labelids,
            ),
            encoding="utf-8",
        )
    return root


def test_build_takeout_inventory_types_display_names() -> None:
    """Takeout display names map to the API's system-label IDs."""
    data = labels_module.build_takeout_inventory(
        {
            "Category Promotions": 5,
            "Inbox": 3,
            "Important": 2,
            "Archived": 4,
            "Unread": 4,
            "Category Bills": 1,
            "Slickdeals Alerts <deals@da.slickdeals.net>": 1,
        }
    )
    by_name = {entry["name"]: entry["type"] for entry in data}
    assert by_name["Category Promotions"] == "system"
    assert by_name["Inbox"] == "system"
    assert by_name["Important"] == "system"
    # Pseudo-labels and custom labels are not system labels.
    assert by_name["Archived"] == "user"
    assert by_name["Unread"] == "user"
    assert by_name["Category Bills"] == "user"
    assert by_name["Slickdeals Alerts <deals@da.slickdeals.net>"] == "user"


def test_labels_from_takeout_uses_index(tmp_path: Path) -> None:
    root = _labeled_reports(tmp_path)
    index_db.build_index(root)
    result = runner.invoke(app, ["labels", "from-takeout", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    assert "from index" in result.output
    data = json.loads(
        (tmp_path / "derived" / "labels" / "labels.json").read_text(encoding="utf-8")
    )
    assert data == [
        {
            "id": "INBOX",
            "name": "INBOX",
            "type": "system",
            "messagesTotal": 3,
            "messagesUnread": None,
        },
        {
            "id": "Receipts",
            "name": "Receipts",
            "type": "user",
            "messagesTotal": 2,
            "messagesUnread": None,
        },
        {
            "id": "SENT",
            "name": "SENT",
            "type": "system",
            "messagesTotal": 2,
            "messagesUnread": None,
        },
        {
            "id": "Work",
            "name": "Work",
            "type": "user",
            "messagesTotal": 5,
            "messagesUnread": None,
        },
    ]
    # The index and viewer read the inventory back unchanged.
    assert [row["name"] for row in index_db._read_labels(root)] == [
        "INBOX",
        "Receipts",
        "SENT",
        "Work",
    ]


def test_labels_from_takeout_falls_back_to_reports(tmp_path: Path) -> None:
    root = _labeled_reports(tmp_path)
    result = runner.invoke(app, ["labels", "from-takeout", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    assert "from reports" in result.output
    data = json.loads(
        (tmp_path / "derived" / "labels" / "labels.json").read_text(encoding="utf-8")
    )
    assert [(row["name"], row["messagesTotal"]) for row in data] == [
        ("INBOX", 3),
        ("Receipts", 2),
        ("SENT", 2),
        ("Work", 5),
    ]


def test_labels_from_takeout_refuses_missing_exports_dir(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["labels", "from-takeout", "--exports-dir", str(tmp_path / "no-exports")]
    )
    assert result.exit_code != 0
    assert "No exports directory" in result.output


def test_labels_from_takeout_empty_exports(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    root.mkdir()
    result = runner.invoke(app, ["labels", "from-takeout", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    data = json.loads(
        (tmp_path / "derived" / "labels" / "labels.json").read_text(encoding="utf-8")
    )
    assert data == []


def _mangled_reports(tmp_path: Path) -> Path:
    """Reports whose Labels are the pre-2.26.0 naive-split fragments."""
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Example" / "sender_at_example_com")
    label_sets = [
        ["INBOX", '"""Rogers', 'Inc"" <rogers@example.com>"', "SENT"],
        ["INBOX", "Work"],
        ['"Work', 'Personal"'],
    ]
    for i, labelids in enumerate(label_sets):
        (sender_dir / f"2026-07-21_1000_Report{i:04d}.md").write_text(
            _make_report(
                sender="Fictional Sender <sender@example.com>",
                subject=f"Report {i:04d}",
                date=datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
                brand="Example",
                body_plain=f"body {i}",
                message_id=f"prog-{i}",
                labelids=labelids,
            ),
            encoding="utf-8",
        )
    return root


def _report_labels(root: Path) -> list[list[str]]:
    labels = []
    for path in sorted(root.rglob("*.md")):
        row, _body = index_db._parse_report_file(path, root)
        labels.append(json.loads(row["labels"]))
    return labels


def test_labels_repair_fixes_mangled_labels(tmp_path: Path) -> None:
    root = _mangled_reports(tmp_path)
    before = _report_labels(root)
    assert before[0][1] == '"""Rogers'
    result = runner.invoke(app, ["labels", "repair", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    assert "2 changed, 1 unchanged" in result.output
    after = _report_labels(root)
    assert after == [
        ["INBOX", '"Rogers, Inc" <rogers@example.com>', "SENT"],
        ["INBOX", "Work"],
        ["Work, Personal"],
    ]
    # Nothing else in the reports changed: same rows, same bodies.
    for path in sorted(root.rglob("*.md")):
        row, body = index_db._parse_report_file(path, root)
        assert row["brand"] == "Example"
        assert row["sender"] == "Fictional Sender <sender@example.com>"
        assert body.startswith("body ")


def test_labels_repair_dry_run_writes_nothing(tmp_path: Path) -> None:
    root = _mangled_reports(tmp_path)
    before = _report_labels(root)
    result = runner.invoke(
        app, ["labels", "repair", "--exports-dir", str(root), "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "2 would change" in result.output
    assert "Dry run" in result.output
    assert _report_labels(root) == before


def test_labels_repair_is_idempotent(tmp_path: Path) -> None:
    root = _mangled_reports(tmp_path)
    assert (
        runner.invoke(app, ["labels", "repair", "--exports-dir", str(root)]).exit_code
        == 0
    )
    # A second run must not split or strip the corrected labels.
    result = runner.invoke(app, ["labels", "repair", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    assert "0 changed, 3 unchanged" in result.output
    assert _report_labels(root) == [
        ["INBOX", '"Rogers, Inc" <rogers@example.com>', "SENT"],
        ["INBOX", "Work"],
        ["Work, Personal"],
    ]


def test_labels_repair_limit(tmp_path: Path) -> None:
    root = _mangled_reports(tmp_path)
    result = runner.invoke(
        app, ["labels", "repair", "--exports-dir", str(root), "--limit", "1"]
    )
    assert result.exit_code == 0, result.output
    assert "1 report(s) checked" in result.output


def test_labels_repair_refuses_missing_exports_dir(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["labels", "repair", "--exports-dir", str(tmp_path / "no-exports")]
    )
    assert result.exit_code != 0
    assert "No exports directory" in result.output


def test_labels_repair_reports_progress(tmp_path: Path) -> None:
    root = _mangled_reports(tmp_path)
    calls: list[tuple[int, int]] = []
    result = index_db.repair_report_labels(
        root, dry_run=True, progress=lambda done, total: calls.append((done, total))
    )
    assert result["checked"] == 3
    # The scale line goes up front, before any report is checked.
    assert calls[0] == (0, 3)


def test_labels_repair_cli_reports_progress(tmp_path: Path) -> None:
    root = _mangled_reports(tmp_path)
    result = runner.invoke(
        app, ["labels", "repair", "--exports-dir", str(root), "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "Repairing 3 report(s)..." in result.output
    result = runner.invoke(
        app,
        ["labels", "repair", "--exports-dir", str(root), "--dry-run", "--quiet"],
    )
    assert result.exit_code == 0, result.output
    assert "Repairing" not in result.output


def test_labels_repair_unfolds_folded_labels(tmp_path: Path) -> None:
    """A stored label carrying a fold newline ("Category\\n Updates")
    is unfolded to "Category Updates" and the sender label after it
    is kept — not dropped, as the pre-fix repair did."""
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Example" / "sender_at_example_com")
    (sender_dir / "2026-07-21_1000_Report0000.md").write_text(
        _make_report(
            sender="Fictional Sender <sender@example.com>",
            subject="Report 0000",
            date=datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
            brand="Example",
            body_plain="body 0",
            message_id="prog-0",
            labelids=[
                "Archived",
                "Important",
                "Opened",
                "Category\n Updates",
                "Amazon/account-update@amazon.com",
            ],
        ),
        encoding="utf-8",
    )
    result = runner.invoke(app, ["labels", "repair", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    assert "1 changed, 0 unchanged" in result.output
    assert _report_labels(root) == [
        [
            "Archived",
            "Important",
            "Opened",
            "Category Updates",
            "Amazon/account-update@amazon.com",
        ]
    ]
    # Idempotent: a second run changes nothing.
    result = runner.invoke(app, ["labels", "repair", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    assert "0 changed, 1 unchanged" in result.output


def test_labels_repair_reports_failed_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed write is recorded with the report path and a reason,
    and the file is left with its original (mangled) labels."""
    root = _mangled_reports(tmp_path)
    before = _report_labels(root)

    def _boom(path: Path, text: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(index_db, "write_text_atomic", _boom)
    result = index_db.repair_report_labels(root)
    assert result["failed"] == 2
    assert result["changed"] == 0
    assert len(result["failures"]) == 2
    assert {f["report"] for f in result["failures"]} == {
        "Example/sender_at_example_com/2026-07-21_1000_Report0000.md",
        "Example/sender_at_example_com/2026-07-21_1000_Report0002.md",
    }
    assert all(f["reason"] for f in result["failures"])
    assert _report_labels(root) == before


def test_labels_repair_cli_prints_failed_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The CLI prints each failed report's path and reason."""
    root = _mangled_reports(tmp_path)

    def _boom(path: Path, text: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(index_db, "write_text_atomic", _boom)
    result = runner.invoke(app, ["labels", "repair", "--exports-dir", str(root)])
    assert result.exit_code == 0, result.output
    assert "2 failed" in result.output
    assert "2026-07-21_1000_Report0000.md" in result.output
    assert "2026-07-21_1000_Report0002.md" in result.output
    assert "write or verification read failed" in result.output


def _snapshot(root: Path) -> list[tuple[str, str]]:
    return sorted(
        (path.relative_to(root).as_posix(), path.read_text(encoding="utf-8"))
        for path in root.rglob("*.md")
    )


def test_labels_repair_workers_matches_sequential(tmp_path: Path) -> None:
    """--workers 2 repairs exactly what sequential repair repairs."""
    root_a = _mangled_reports(tmp_path / "a")
    root_b = _mangled_reports(tmp_path / "b")
    result_a = index_db.repair_report_labels(root_a)
    result_b = index_db.repair_report_labels(root_b, workers=2)
    assert result_a["changed"] == result_b["changed"] == 2
    assert result_a["failed"] == result_b["failed"] == 0
    assert _snapshot(root_a) == _snapshot(root_b)


def test_labels_repair_workers_falls_back_when_pool_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A pool that cannot be created falls back to sequential repair."""
    root = _mangled_reports(tmp_path)

    def _boom(*args: object, **kwargs: object) -> object:
        raise OSError("no processes")

    monkeypatch.setattr(index_db, "ProcessPoolExecutor", _boom)
    result = index_db.repair_report_labels(root, workers=4)
    assert result["changed"] == 2
    assert result["failed"] == 0
    assert _report_labels(root)[0][1] == '"Rogers, Inc" <rogers@example.com>'


def test_labels_repair_workers_refused_below_one(tmp_path: Path) -> None:
    """--workers 0 is refused, like --limit 0."""
    root = _mangled_reports(tmp_path)
    result = runner.invoke(
        app, ["labels", "repair", "--exports-dir", str(root), "--workers", "0"]
    )
    assert result.exit_code != 0
    assert "--workers needs at least 1" in _strip_ansi(result.output)


def test_labels_repair_multi_line_quoted_label(tmp_path: Path) -> None:
    """A label that YAML dumps as a multi-line double-quoted scalar
    (long, quoted, folded) is repaired, not failed: the block splice
    must consume the item's indented continuation lines, or a stray
    line breaks the frontmatter and the verification restores it."""
    root = tmp_path / "exports"
    sender_dir = ensure_directory(root / "Individual" / "webmaster_at_psx-scene_com")
    (sender_dir / "2018-01-29_0002_Report.md").write_text(
        _make_report(
            sender="Fictional Sender <sender@example.com>",
            subject="Report 0000",
            date=datetime(2018, 1, 29, 0, 2, tzinfo=timezone.utc),
            brand="Individual",
            body_plain="body 0",
            message_id="psx-0",
            labelids=[
                "Archived",
                "Opened",
                "Category Updates",
                '""PSX-SCENE Forum\n Discussion for Sony PlayStation/'
                'PsOne/PS2/PS3/PSP/PS VITA""\n <webmaster@psx-scene.com>',
            ],
        ),
        encoding="utf-8",
    )
    result = index_db.repair_report_labels(root)
    assert result["changed"] == 1
    assert result["failed"] == 0
    assert result["failures"] == []
    assert _report_labels(root) == [
        [
            "Archived",
            "Opened",
            "Category Updates",
            '""PSX-SCENE Forum Discussion for Sony PlayStation/'
            'PsOne/PS2/PS3/PSP/PS VITA"" <webmaster@psx-scene.com>',
        ]
    ]
