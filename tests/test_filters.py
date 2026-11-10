"""Filters tests: the live list call, the CLI export, and the viewer page."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.cli.filters as filters_module
from gmail_toolkit.auth import SCOPES
from gmail_toolkit.cli.main import app
from gmail_toolkit.gmail_api import list_filters
from gmail_toolkit.viewer import create_app
from tests.conftest import FakeService

runner = CliRunner()

_FILTERS = [
    {
        "id": "1",
        "criteria": {"from": "amazon.com"},
        "action": {"addLabelIds": ["Label_1"], "removeLabelIds": ["INBOX"]},
    },
    {
        "id": "2",
        "criteria": {"query": "has:attachment larger:5M"},
        "action": {"addLabelIds": ["Label_2"]},
    },
    {"id": "3", "criteria": {}, "action": {}},
]


def test_list_filters_returns_criteria_and_action() -> None:
    assert list_filters(FakeService(filters=_FILTERS)) == _FILTERS
    assert list_filters(FakeService()) == []


def test_filters_list_writes_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        filters_module, "get_gmail_service", lambda: FakeService(filters=_FILTERS)
    )
    output = tmp_path / "filters.json"
    result = runner.invoke(app, ["filters", "list", "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text(encoding="utf-8")) == _FILTERS
    assert "3 filter(s) saved to" in result.output
    assert "from=amazon.com" in result.output
    assert "addLabelIds=Label_1" in result.output


def test_filters_scope_is_present() -> None:
    assert "https://www.googleapis.com/auth/gmail.settings.basic" in SCOPES


def _filters_fixture(tmp_path: Path) -> Path:
    root = tmp_path / "exports"
    (root / "filters").mkdir(parents=True)
    (root / "filters" / "filters.json").write_text(
        json.dumps(_FILTERS), encoding="utf-8"
    )
    (root / "labels").mkdir(parents=True)
    (root / "labels" / "labels.json").write_text(
        json.dumps(
            [
                {"id": "Label_1", "name": "Amazon", "type": "user"},
                {"id": "Label_2", "name": "Big attachments", "type": "user"},
            ]
        ),
        encoding="utf-8",
    )
    return root


def test_filters_page_resolves_label_ids(tmp_path: Path) -> None:
    root = _filters_fixture(tmp_path)
    response = create_app(root).test_client().get("/filters")
    assert response.status_code == 200
    # The opaque IDs are resolved to label names via the inventory.
    assert b"Amazon" in response.data
    assert b"Big attachments" in response.data
    assert b"Label_1" not in response.data
    assert b"Label_2" not in response.data
    assert b"from:" in response.data
    assert b"amazon.com" in response.data
    assert b"3 filter(s)" in response.data


def test_filters_page_missing_inventory(tmp_path: Path) -> None:
    response = create_app(tmp_path / "no-exports").test_client().get("/filters")
    assert response.status_code == 200
    assert b"No filter list found" in response.data


def test_filters_page_unresolved_id_kept(tmp_path: Path) -> None:
    """A label ID with no inventory entry keeps its raw value."""
    root = tmp_path / "exports"
    (root / "filters").mkdir(parents=True)
    (root / "filters" / "filters.json").write_text(
        json.dumps(
            [
                {
                    "id": "9",
                    "criteria": {"from": "example.com"},
                    "action": {"addLabelIds": ["Label_9"]},
                }
            ]
        ),
        encoding="utf-8",
    )
    response = create_app(root).test_client().get("/filters")
    assert response.status_code == 200
    assert b"Label_9" in response.data


_WEB_UI_EXPORT = "\n".join(
    [
        "| The following filters are applied to all incoming mail: |  |  |",
        "| :---- | :---- | ----: |",
        "|  | Matches: **from:(news@example.com)** Do this: Skip Inbox, "
        'Apply label "Example News \\<news@example.com\\>" | editdelete |',
        "|  | Matches: **from:(alerts@example.org)** Do this: Skip Inbox, "
        "Never send it to Spam | editdelete |",
        "|  | Matches: **list:(AMF Bowling Co.)** Do this: Skip Inbox, "
        'Apply label "Retail/\\~AMF Bowling\\~", '
        "Never send it to Spam | editdelete |",
        "|  | Matches: **from:(shop@example.com)** Do this: Skip Inbox, "
        'Apply label "Retail/"Bed Bath & Beyond" '
        '\\<shop@example.com\\>", Never send it to Spam | editdelete |',
        "|  | Matches: **from:(info@example.com)** Do this: Skip Inbox, "
        'Star it, Apply label "Pilot" | editdelete |',
        "|  | Do this: | editdelete |",
        "|  | Matches: **to:(someone@example.com)** Do this: Skip Inbox | editdelete |",
        "|  | Matches: **from:(x@example.com)** Do this: Skip Inbox, "
        "Forward to someone@example.com | editdelete |",
    ]
)


def test_parse_web_ui_filters() -> None:
    filters, skipped = filters_module.parse_web_ui_filters(_WEB_UI_EXPORT)
    assert [entry["id"] for entry in filters] == [
        "imported-0001",
        "imported-0002",
        "imported-0003",
        "imported-0004",
        "imported-0005",
    ]
    assert filters[0]["criteria"] == {"from": "news@example.com"}
    assert filters[0]["action"] == {
        "addLabelIds": ["Example News <news@example.com>"],
        "removeLabelIds": ["INBOX"],
    }
    assert filters[1]["criteria"] == {"from": "alerts@example.org"}
    assert filters[1]["action"] == {"removeLabelIds": ["INBOX", "SPAM"]}
    # A list: criteria has no API field of its own; it is a query.
    assert filters[2]["criteria"] == {"query": "list:(AMF Bowling Co.)"}
    assert filters[2]["action"] == {
        "addLabelIds": ["Retail/~AMF Bowling~"],
        "removeLabelIds": ["INBOX", "SPAM"],
    }
    # A label that itself contains quotes survives the greedy match.
    assert filters[3]["action"]["addLabelIds"] == [
        'Retail/"Bed Bath & Beyond" <shop@example.com>'
    ]
    # Star it is the STARRED system label.
    assert filters[4]["action"] == {
        "addLabelIds": ["Pilot", "STARRED"],
        "removeLabelIds": ["INBOX"],
    }
    # The empty row, the unknown criteria, and the unknown action are
    # skipped with a reason; the header and separator are silent.
    assert skipped == [
        (8, "no Matches criteria"),
        (9, "unknown criteria operator in 'to:(someone@example.com)'"),
        (
            10,
            "unknown action in 'Skip Inbox, Forward to someone@example.com'",
        ),
    ]


def test_filters_import_writes_json(tmp_path: Path) -> None:
    source = tmp_path / "filters.md"
    source.write_text(_WEB_UI_EXPORT, encoding="utf-8")
    output = tmp_path / "filters.json"
    result = runner.invoke(
        app, ["filters", "import", str(source), "--output", str(output)]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(output.read_text(encoding="utf-8"))
    assert len(data) == 5
    assert data[0]["id"] == "imported-0001"
    assert "Imported 5 filter(s) from" in result.output
    assert "skipped line 8: no Matches criteria" in result.output
    assert "not live API data" in result.output


def test_filters_import_missing_file(tmp_path: Path) -> None:
    result = runner.invoke(app, ["filters", "import", str(tmp_path / "nope.md")])
    assert result.exit_code != 0
    assert "no such file" in result.output


def test_filters_page_renders_imported_filters(tmp_path: Path) -> None:
    """Imported filters display like live ones in the viewer."""
    filters, _skipped = filters_module.parse_web_ui_filters(_WEB_UI_EXPORT)
    root = tmp_path / "exports"
    (root / "filters").mkdir(parents=True)
    (root / "filters" / "filters.json").write_text(
        json.dumps(filters), encoding="utf-8"
    )
    # From-takeout inventory shape: the id is the label name.
    (root / "labels").mkdir(parents=True)
    (root / "labels" / "labels.json").write_text(
        json.dumps(
            [
                {
                    "id": "Example News <news@example.com>",
                    "name": "Example News <news@example.com>",
                    "type": "user",
                },
                {"id": "Pilot", "name": "Pilot", "type": "user"},
            ]
        ),
        encoding="utf-8",
    )
    response = create_app(root).test_client().get("/filters")
    assert response.status_code == 200
    assert b"5 filter(s)" in response.data
    assert b"Example News" in response.data
    assert b"Pilot" in response.data
    assert b"list:(AMF Bowling Co.)" in response.data
    assert b"STARRED" in response.data
