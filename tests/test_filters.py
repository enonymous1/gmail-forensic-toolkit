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
