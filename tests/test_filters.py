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


def _xml_entries(xml_text: str) -> list[dict[str, str]]:
    """Parse Gmail filter XML into one {property: value} dict per entry."""
    import xml.etree.ElementTree as ET

    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "apps": "http://schemas.google.com/apps/2006",
    }
    root = ET.fromstring(xml_text)
    entries = []
    for entry in root.findall("atom:entry", ns):
        props = {}
        for prop in entry.findall("apps:property", ns):
            props[prop.get("name")] = prop.get("value")
        entries.append(props)
    return entries


def test_filters_export_xml_from_md(tmp_path: Path) -> None:
    source = tmp_path / "filters.md"
    source.write_text(_WEB_UI_EXPORT, encoding="utf-8")
    output = tmp_path / "mailFilters.xml"
    result = runner.invoke(
        app, ["filters", "export", str(source), "--output", str(output)]
    )
    assert result.exit_code == 0, result.output
    assert "Exported 5 filter(s)" in result.output
    entries = _xml_entries(output.read_text(encoding="utf-8"))
    assert len(entries) == 5
    assert entries[0] == {
        "from": "news@example.com",
        "label": "Example News <news@example.com>",
        "shouldArchive": "true",
    }
    assert entries[1] == {
        "from": "alerts@example.org",
        "shouldArchive": "true",
        "shouldNeverSpam": "true",
    }
    # A list: criteria is a search query, so it becomes hasTheWord.
    assert entries[2]["hasTheWord"] == "list:(AMF Bowling Co.)"
    assert entries[2]["label"] == "Retail/~AMF Bowling~"
    # A label that itself contains quotes survives the round trip.
    assert entries[3]["label"] == 'Retail/"Bed Bath & Beyond" <shop@example.com>'
    assert entries[4]["label"] == "Pilot"
    assert entries[4]["shouldStar"] == "true"


def test_filters_export_xml_resolves_label_ids(tmp_path: Path) -> None:
    """A live filter's opaque label ID becomes the label name."""
    source = tmp_path / "filters.json"
    source.write_text(
        json.dumps(
            [
                {
                    "id": "abc123",
                    "criteria": {"from": "news@example.com"},
                    "action": {
                        "addLabelIds": ["Label_9"],
                        "removeLabelIds": ["INBOX"],
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    labels = tmp_path / "labels.json"
    labels.write_text(
        json.dumps([{"id": "Label_9", "name": "Example News", "type": "user"}]),
        encoding="utf-8",
    )
    output = tmp_path / "mailFilters.xml"
    result = runner.invoke(
        app,
        [
            "filters",
            "export",
            str(source),
            "--output",
            str(output),
            "--labels",
            str(labels),
        ],
    )
    assert result.exit_code == 0, result.output
    entries = _xml_entries(output.read_text(encoding="utf-8"))
    assert entries[0]["label"] == "Example News"
    assert entries[0]["shouldArchive"] == "true"


def test_filters_export_xml_unresolved_label_id_warns(tmp_path: Path) -> None:
    """An opaque label ID with no inventory is skipped, not invented."""
    source = tmp_path / "filters.json"
    source.write_text(
        json.dumps(
            [
                {
                    "id": "abc123",
                    "criteria": {"from": "news@example.com"},
                    "action": {"addLabelIds": ["Label_9"]},
                }
            ]
        ),
        encoding="utf-8",
    )
    output = tmp_path / "mailFilters.xml"
    result = runner.invoke(
        app, ["filters", "export", str(source), "--output", str(output)]
    )
    assert result.exit_code == 0, result.output
    assert "unresolved label id 'Label_9'" in result.output
    entries = _xml_entries(output.read_text(encoding="utf-8"))
    assert "label" not in entries[0]


def test_filters_export_xml_size_criteria() -> None:
    """An API size becomes size + sizeOperator + sizeUnit."""
    xml, _warnings = filters_module.filters_to_xml(
        [
            {
                "id": "x",
                "criteria": {
                    "from": "big@example.com",
                    "size": "5MB",
                    "sizeComparison": "larger",
                },
                "action": {"removeLabelIds": ["INBOX"]},
            }
        ]
    )
    entries = _xml_entries(xml)
    assert entries[0]["size"] == "5"
    assert entries[0]["sizeOperator"] == "s_sl"
    assert entries[0]["sizeUnit"] == "s_smb"


def test_filters_export_missing_file(tmp_path: Path) -> None:
    result = runner.invoke(app, ["filters", "export", str(tmp_path / "nope.md")])
    assert result.exit_code != 0
    assert "no such file" in result.output


def _make_xml(entries: list[list[tuple[str, str]]]) -> str:
    """Build a Gmail filter XML export from per-entry property lists."""
    import xml.etree.ElementTree as ET

    atom = "http://www.w3.org/2005/Atom"
    apps = "http://schemas.google.com/apps/2006"
    ET.register_namespace("", atom)
    ET.register_namespace("apps", apps)
    feed = ET.Element(f"{{{atom}}}feed")
    for props in entries:
        entry = ET.SubElement(feed, f"{{{atom}}}entry")
        for name, value in props:
            prop = ET.SubElement(entry, f"{{{apps}}}property")
            prop.set("name", name)
            prop.set("value", value)
    return ET.tostring(feed, encoding="unicode")


def test_parse_web_ui_filters_xml() -> None:
    xml = _make_xml(
        [
            [
                ("from", "news@example.com"),
                ("label", "Example News"),
                ("shouldArchive", "true"),
            ],
            [
                ("hasTheWord", "list:(AMF Bowling Co.)"),
                ("label", "Retail/~AMF Bowling~"),
                ("shouldArchive", "true"),
                ("shouldNeverSpam", "true"),
            ],
            [
                ("from", "big@example.com"),
                ("size", "5"),
                ("sizeOperator", "s_sl"),
                ("sizeUnit", "s_smb"),
                ("shouldStar", "true"),
            ],
            [
                ("from", "x@example.com"),
                ("smartLabelToApply", "^smartlabel_promo"),
                ("forwardTo", "fwd@example.com"),
            ],
            [
                ("from", "multi@example.com"),
                ("label", "One"),
                ("label", "Two"),
                ("shouldArchive", "true"),
            ],
            [("from", "bad@example.com"), ("bogusProp", "x")],
            [("shouldArchive", "true")],
        ]
    )
    filters, skipped = filters_module.parse_web_ui_filters_xml(xml)
    assert [entry["id"] for entry in filters] == [
        "imported-0001",
        "imported-0002",
        "imported-0003",
        "imported-0004",
        "imported-0005",
    ]
    assert filters[0]["criteria"] == {"from": "news@example.com"}
    assert filters[0]["action"] == {
        "addLabelIds": ["Example News"],
        "removeLabelIds": ["INBOX"],
    }
    assert filters[1]["criteria"] == {"query": "list:(AMF Bowling Co.)"}
    assert filters[1]["action"] == {
        "addLabelIds": ["Retail/~AMF Bowling~"],
        "removeLabelIds": ["INBOX", "SPAM"],
    }
    assert filters[2]["criteria"] == {
        "from": "big@example.com",
        "size": "5 MB",
        "sizeComparison": "larger",
    }
    assert filters[2]["action"] == {"addLabelIds": ["STARRED"]}
    assert filters[3]["action"] == {
        "addLabelIds": ["CATEGORY_PROMOTIONS"],
        "forwardTo": "fwd@example.com",
    }
    # A filter can carry several label properties.
    assert filters[4]["action"]["addLabelIds"] == ["One", "Two"]
    # The unknown property and the entry with no criteria are skipped.
    assert skipped == [
        (6, "unknown property 'bogusProp'"),
        (7, "no criteria"),
    ]


def test_filters_import_xml_writes_json(tmp_path: Path) -> None:
    source = tmp_path / "mailFilters.xml"
    source.write_text(
        _make_xml(
            [
                [
                    ("from", "news@example.com"),
                    ("label", "Example News"),
                    ("shouldArchive", "true"),
                ],
                [
                    ("hasTheWord", "list:(AMF Bowling Co.)"),
                    ("label", "Retail/~AMF Bowling~"),
                    ("shouldArchive", "true"),
                ],
            ]
        ),
        encoding="utf-8",
    )
    output = tmp_path / "filters.json"
    result = runner.invoke(
        app, ["filters", "import", str(source), "--output", str(output)]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(output.read_text(encoding="utf-8"))
    assert len(data) == 2
    assert data[0]["id"] == "imported-0001"
    assert data[0]["criteria"] == {"from": "news@example.com"}
    assert data[1]["criteria"] == {"query": "list:(AMF Bowling Co.)"}
    assert "Imported 2 filter(s) from" in result.output
    assert "not live API data" in result.output


def test_filters_import_xml_round_trip() -> None:
    """Export -> import -> export keeps the same XML properties."""
    original = [
        {
            "id": "1",
            "criteria": {"from": "news@example.com"},
            "action": {
                "addLabelIds": ["Example News"],
                "removeLabelIds": ["INBOX"],
            },
        },
        {
            "id": "2",
            "criteria": {
                "query": "list:(AMF Bowling Co.)",
                "size": "5MB",
                "sizeComparison": "larger",
            },
            "action": {
                "addLabelIds": ["Retail/~AMF Bowling~", "STARRED"],
                "removeLabelIds": ["INBOX", "SPAM"],
            },
        },
    ]
    xml_first, _warnings = filters_module.filters_to_xml(original)
    imported, skipped = filters_module.parse_web_ui_filters_xml(xml_first)
    assert skipped == []
    assert len(imported) == 2
    xml_second, _warnings = filters_module.filters_to_xml(imported)
    assert _xml_entries(xml_first) == _xml_entries(xml_second)


def test_filters_import_unsupported_suffix(tmp_path: Path) -> None:
    source = tmp_path / "filters.txt"
    source.write_text("not a filter export", encoding="utf-8")
    result = runner.invoke(app, ["filters", "import", str(source)])
    assert result.exit_code != 0
    assert "unsupported filter source" in result.output
