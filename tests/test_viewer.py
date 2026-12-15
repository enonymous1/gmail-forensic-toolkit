"""Viewer tests: Flask test client against synthetic exports (no server)."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gmail_toolkit.cli.main import app
from gmail_toolkit.viewer import create_app

runner = CliRunner()

_REPORT_1 = """---
Brand: Example
Sender: Fictional Sender <sender@example.com>
ToolkitVersion: 2.3.0
Date: '2026-07-21 10:00:00'
Timezone: '-0400'
Subject: 'Security alert: meeting invite'
MessageID: msg-1
Type: Meeting
Scope: Direct (1:1)
---

> [!INFO] **Forensic Classification**
> - **Brand**: Example

# Hello

Some body text.
"""

_REPORT_2 = """---
Brand: Other
Sender: Another Sender <other@example.com>
ToolkitVersion: 2.3.0
Date: '2026-07-20 09:00:00'
Timezone: '-0400'
Subject: 'Weekly newsletter'
MessageID: msg-2
Type: Newsletter
Scope: Bulk
---

# Newsletter

Weekly content.
"""

_REPORT_NO_DATE = """---
Brand: Example
Sender: No Date <nodate@example.com>
ToolkitVersion: 2.3.0
Subject: 'No date here'
MessageID: msg-nodate
Type: Meeting
Scope: Direct (1:1)
---

# No date
"""

# Faceted-filter fixtures: three reports whose brands, senders, dates,
# and labels overlap in a way that makes cascading visible.
_REPORT_FACET_A = """---
Brand: Example
Sender: Fictional Sender <sender@example.com>
ToolkitVersion: 2.3.0
Date: '2026-07-21 10:00:00'
Timezone: '-0400'
Subject: 'Receipt from Example'
MessageID: msg-facet-a
Type: Receipt
Scope: Direct (1:1)
Labels: ['INBOX', 'Receipts']
---

# Receipt A
"""

_REPORT_FACET_B = """---
Brand: Other
Sender: Another Sender <other@example.com>
ToolkitVersion: 2.3.0
Date: '2026-07-20 09:00:00'
Timezone: '-0400'
Subject: 'Weekly newsletter'
MessageID: msg-facet-b
Type: Newsletter
Scope: Bulk
Labels: ['INBOX', 'News']
---

# Newsletter B
"""

_REPORT_FACET_C = """---
Brand: Example
Sender: Fictional Sender <sender@example.com>
ToolkitVersion: 2.3.0
Date: '2026-07-20 11:00:00'
Timezone: '-0400'
Subject: 'Second receipt'
MessageID: msg-facet-c
Type: Receipt
Scope: Direct (1:1)
Labels: ['Receipts']
---

# Receipt C
"""


@pytest.fixture
def exports_dir(tmp_path: Path) -> Path:
    root = tmp_path / "exports"
    sender_dir = root / "Example" / "sender_at_example_com"
    sender_dir.mkdir(parents=True)
    (sender_dir / "2026-07-21_1000_Security.md").write_text(_REPORT_1, encoding="utf-8")
    other_dir = root / "Other" / "other_at_example_com"
    other_dir.mkdir(parents=True)
    (other_dir / "2026-07-20_0900_Newsletter.md").write_text(
        _REPORT_2, encoding="utf-8"
    )
    (root / "labels").mkdir()
    (root / "labels" / "labels.json").write_text(
        json.dumps(
            [
                {
                    "id": "INBOX",
                    "name": "INBOX",
                    "type": "system",
                    "messagesTotal": 42,
                    "messagesUnread": 3,
                },
                {"id": "Label_1", "name": "Example", "type": "user"},
            ]
        ),
        encoding="utf-8",
    )
    (root / "calendar").mkdir()
    with (root / "calendar" / "calendars.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=["Calendar Name", "Calendar ID"])
        writer.writeheader()
        writer.writerow(
            {"Calendar Name": "Fictional Calendar", "Calendar ID": "primary"}
        )
    events_dir = root / "calendar" / "events" / "primary"
    events_dir.mkdir(parents=True)
    with (events_dir / "events.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["Event Name", "Start Time", "End Time", "Description"],
        )
        writer.writeheader()
        writer.writerow(
            {
                "Event Name": "Fictional Standup",
                "Start Time": "2026-10-28T09:00:00-04:00",
                "End Time": "2026-10-28T09:30:00-04:00",
                "Description": "Daily sync",
            }
        )
    return root


def test_home_shows_counts(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/")
    assert response.status_code == 200
    assert b"2 report(s)" in response.data
    assert b"2 sender(s)" in response.data
    assert b"2 label(s)" in response.data
    assert b"1 calendar event(s)" in response.data


def test_home_links_senders_and_brands(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/")
    assert response.status_code == 200
    assert b'href="/senders"' in response.data
    assert b'href="/brands"' in response.data


def test_senders_page_lists_senders_with_counts(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/senders")
    assert response.status_code == 200
    assert b"Fictional Sender" in response.data
    assert b"Another Sender" in response.data
    # Each sender links to its reports.
    assert b'href="/reports?sender=' in response.data


def test_brands_page_lists_brands_with_counts(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/brands")
    assert response.status_code == 200
    assert b"Example" in response.data
    assert b"Other" in response.data
    assert b'href="/reports?brand=Example"' in response.data
    assert b'href="/reports?brand=Other"' in response.data


def test_reports_sender_filter(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get(
        "/reports",
        query_string={"sender": "Fictional Sender <sender@example.com>"},
    )
    assert response.status_code == 200
    assert b"Security alert" in response.data
    assert b"Weekly newsletter" not in response.data
    assert b"1 report(s)" in response.data


def test_senders_and_brands_pages_from_index(tmp_path: Path) -> None:
    root = _indexed_exports(tmp_path, count=4)
    client = create_app(root).test_client()
    response = client.get("/senders")
    assert response.status_code == 200
    assert b"Fictional Sender" in response.data
    assert b"4" in response.data
    response = client.get("/brands")
    assert response.status_code == 200
    assert b"Example" in response.data
    assert b"Other" in response.data
    # The index-backed reports page filters by sender too.
    response = client.get(
        "/reports",
        query_string={"sender": "Fictional Sender <sender@example.com>"},
    )
    assert b"4 report(s)" in response.data


def test_dates_page_lists_days_with_counts(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/dates")
    assert response.status_code == 200
    assert b"2026-07-21" in response.data
    assert b"2026-07-20" in response.data
    # Newest day first.
    assert response.data.index(b"2026-07-21") < response.data.index(b"2026-07-20")
    # Each day links to its reports.
    assert b'href="/reports?date=2026-07-21"' in response.data
    assert b'href="/reports?date=2026-07-20"' in response.data


def test_dates_page_from_index(tmp_path: Path) -> None:
    # 30 reports at hourly instants from 2026-07-01 UTC: 24 on the
    # 1st, 6 on the 2nd.
    root = _indexed_exports(tmp_path, count=30)
    client = create_app(root).test_client()
    response = client.get("/dates")
    assert response.status_code == 200
    assert b"2026-07-02" in response.data
    assert b"2026-07-01" in response.data
    assert response.data.index(b"2026-07-02") < response.data.index(b"2026-07-01")
    assert b'<td class="num">24</td>' in response.data
    assert b'<td class="num">6</td>' in response.data


def test_dates_page_undated(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    sender_dir = root / "Example" / "sender_at_example_com"
    sender_dir.mkdir(parents=True)
    (sender_dir / "2026-07-21_1000_Security.md").write_text(_REPORT_1, encoding="utf-8")
    (sender_dir / "nodate.md").write_text(_REPORT_NO_DATE, encoding="utf-8")
    client = create_app(root).test_client()
    response = client.get("/dates")
    assert response.status_code == 200
    assert b"2026-07-21" in response.data
    assert b"Undated" in response.data
    # Undated last, and it links to the undated reports.
    assert response.data.index(b"2026-07-21") < response.data.index(b"Undated")
    assert b'href="/reports?date=Undated"' in response.data
    response = client.get("/reports", query_string={"date": "Undated"})
    assert b"No date here" in response.data
    assert b"Security alert" not in response.data
    # Same, index-backed.
    from gmail_toolkit import index_db

    index_db.build_index(root)
    response = client.get("/dates")
    assert response.status_code == 200
    assert b"Undated" in response.data
    assert response.data.index(b"2026-07-21") < response.data.index(b"Undated")
    response = client.get("/reports", query_string={"date": "Undated"})
    assert b"No date here" in response.data
    assert b"Security alert" not in response.data


def test_reports_date_filter(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/reports", query_string={"date": "2026-07-21"})
    assert response.status_code == 200
    assert b"Security alert" in response.data
    assert b"Weekly newsletter" not in response.data
    assert b"1 report(s)" in response.data
    assert b"on 2026-07-21" in response.data
    response = client.get("/reports", query_string={"date": "2026-07-20"})
    assert b"Weekly newsletter" in response.data
    assert b"Security alert" not in response.data


def test_reports_date_filter_from_index(tmp_path: Path) -> None:
    root = _indexed_exports(tmp_path, count=30)
    client = create_app(root).test_client()
    response = client.get("/reports", query_string={"date": "2026-07-02"})
    assert response.status_code == 200
    assert b"Report 024" in response.data
    assert b"Report 000" not in response.data
    assert b"6 report(s)" in response.data
    response = client.get("/reports", query_string={"date": "2026-07-01"})
    assert b"Report 000" in response.data
    assert b"Report 024" not in response.data
    assert b"24 report(s)" in response.data


def test_home_links_dates(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/")
    assert response.status_code == 200
    assert b'href="/dates"' in response.data
    assert b"2 day(s)" in response.data
    assert b"2026-07-20 to 2026-07-21" in response.data


def _faceted_exports(tmp_path: Path) -> Path:
    """Three reports whose dimensions overlap so cascading is visible."""
    root = tmp_path / "exports"
    a_dir = root / "Example" / "sender_at_example_com"
    a_dir.mkdir(parents=True)
    (a_dir / "2026-07-21_1000_ReceiptA.md").write_text(
        _REPORT_FACET_A, encoding="utf-8"
    )
    (a_dir / "2026-07-20_1100_ReceiptC.md").write_text(
        _REPORT_FACET_C, encoding="utf-8"
    )
    b_dir = root / "Other" / "other_at_example_com"
    b_dir.mkdir(parents=True)
    (b_dir / "2026-07-20_0900_NewsletterB.md").write_text(
        _REPORT_FACET_B, encoding="utf-8"
    )
    return root


def _select_options(html: str, name: str) -> list[str]:
    """Unescaped option values of the ``<select name=...>`` in *html*."""
    import html as html_lib
    import re

    match = re.search(rf'<select name="{name}">(.*?)</select>', html, re.S)
    assert match, f"no {name} select"
    return [
        html_lib.unescape(value)
        for value in re.findall(r'<option value="([^"]*)"', match.group(1))
    ]


def test_reports_label_filter(tmp_path: Path) -> None:
    root = _faceted_exports(tmp_path)
    client = create_app(root).test_client()
    response = client.get("/reports", query_string={"label": "Receipts"})
    assert response.status_code == 200
    assert b"Receipt from Example" in response.data
    assert b"Second receipt" in response.data
    assert b"Weekly newsletter" not in response.data
    assert b"2 report(s)" in response.data
    assert b"with label Receipts" in response.data
    response = client.get("/reports", query_string={"label": "News"})
    assert b"Weekly newsletter" in response.data
    assert b"Receipt from Example" not in response.data
    assert b"1 report(s)" in response.data


def test_reports_label_filter_from_index(tmp_path: Path) -> None:
    from gmail_toolkit import index_db

    root = _faceted_exports(tmp_path)
    index_db.build_index(root)
    client = create_app(root).test_client()
    response = client.get("/reports", query_string={"label": "Receipts"})
    assert response.status_code == 200
    assert b"Receipt from Example" in response.data
    assert b"Second receipt" in response.data
    assert b"Weekly newsletter" not in response.data
    assert b"2 report(s)" in response.data
    # An exact label, not a substring: "Receipt" alone matches nothing.
    response = client.get("/reports", query_string={"label": "Receipt"})
    assert b"No reports match" in response.data
    assert b"0 report(s)" in response.data


def test_reports_dropdowns_cascade(tmp_path: Path) -> None:
    root = _faceted_exports(tmp_path)
    client = create_app(root).test_client()
    html = client.get("/reports").get_data(as_text=True)
    assert _select_options(html, "brand") == ["", "Example", "Other"]
    assert _select_options(html, "sender") == [
        "",
        "Another Sender <other@example.com>",
        "Fictional Sender <sender@example.com>",
    ]
    assert _select_options(html, "date") == ["", "2026-07-21", "2026-07-20"]
    assert _select_options(html, "label") == ["", "INBOX", "News", "Receipts"]
    # Picking a brand narrows the other dropdowns to that brand's values.
    html = client.get("/reports", query_string={"brand": "Example"}).get_data(
        as_text=True
    )
    assert _select_options(html, "sender") == [
        "",
        "Fictional Sender <sender@example.com>",
    ]
    assert _select_options(html, "date") == ["", "2026-07-21", "2026-07-20"]
    assert _select_options(html, "label") == ["", "INBOX", "Receipts"]
    # Picking a label narrows everything to that label's reports.
    html = client.get("/reports", query_string={"label": "News"}).get_data(as_text=True)
    assert _select_options(html, "brand") == ["", "Other"]
    assert _select_options(html, "sender") == [
        "",
        "Another Sender <other@example.com>",
    ]
    assert _select_options(html, "date") == ["", "2026-07-20"]
    # The brand dropdown keeps the picked brand selected.
    assert 'value="Example" selected' in client.get(
        "/reports", query_string={"brand": "Example"}
    ).get_data(as_text=True)


def test_reports_dropdowns_cascade_from_index(tmp_path: Path) -> None:
    from gmail_toolkit import index_db

    root = _faceted_exports(tmp_path)
    index_db.build_index(root)
    client = create_app(root).test_client()
    html = client.get("/reports", query_string={"brand": "Example"}).get_data(
        as_text=True
    )
    assert _select_options(html, "sender") == [
        "",
        "Fictional Sender <sender@example.com>",
    ]
    assert _select_options(html, "label") == ["", "INBOX", "Receipts"]
    html = client.get("/reports", query_string={"label": "News"}).get_data(as_text=True)
    assert _select_options(html, "brand") == ["", "Other"]
    assert _select_options(html, "date") == ["", "2026-07-20"]
    # The label filter survives sorting and paging links.
    assert "label=News" in html
    response = client.get(
        "/reports",
        query_string={"label": "News", "sort": "sender_asc"},
    )
    assert response.status_code == 200
    assert b"Weekly newsletter" in response.data


def test_viewer_theme_picker_matches_spec(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    html = client.get("/").get_data(as_text=True)
    # One bare icon button opening a Light/Dark/Auto dropdown; the
    # stored value is the mode, Auto is the default and follows the
    # OS live, and the legacy "system" value maps to Auto.
    assert '<meta name="color-scheme" content="light dark">' in html
    assert 'id="theme-picker-button"' in html
    assert 'aria-haspopup="menu"' in html
    assert 'data-theme-option="light"' in html
    assert 'data-theme-option="dark"' in html
    assert 'data-theme-option="auto"' in html
    assert 'role="menuitemradio"' in html
    assert "theme-check" in html
    assert "Theme: System" not in html
    assert "theme-toggle" not in html
    assert '"gft-theme"' in html
    assert 'saved === "system"' in html
    assert 'localStorage.setItem("gft-theme", "auto")' in html
    assert 'media.addEventListener("change"' in html
    assert "--bg: #1b1b1b" in html
    # Palette tokens are defined once per resolved theme, not
    # quadrupled across media-query and attribute blocks.
    assert html.count("--bg: #fff") == 1
    assert html.count("--bg: #1b1b1b") == 1
    # Thin themed scrollbars with a stable gutter, site-wide.
    assert "scrollbar-gutter: stable" in html
    assert "scrollbar-width: thin" in html
    assert "::-webkit-scrollbar-thumb" in html


def test_every_new_tab_link_has_noopener_noreferrer() -> None:
    # Guard across ALL templates: any link that opens a new tab
    # (external or internal) carries the full rel pair.
    templates = Path(__file__).parent.parent / "src/gmail_toolkit/templates"
    checked = 0
    for template in sorted(templates.glob("*.html")):
        for tag in re.findall(r"<a\b[^>]*>", template.read_text(encoding="utf-8")):
            if 'target="_blank"' in tag:
                checked += 1
                assert 'rel="noopener noreferrer"' in tag, (template.name, tag)
    assert checked >= 4


def test_reports_list_search_and_brand_filter(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/reports")
    assert response.status_code == 200
    assert b"Security alert" in response.data
    assert b"Weekly newsletter" in response.data
    # Newest first.
    assert response.data.index(b"Security alert") < response.data.index(
        b"Weekly newsletter"
    )


def test_reports_workspace_layout(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    html = client.get("/reports").get_data(as_text=True)
    # Three panes: sidebar, grid, inspector, with a drag divider.
    assert 'class="workspace"' in html
    assert 'id="inspector"' in html
    assert 'id="pane-divider"' in html
    # Rows link into the inspector via data-report, not just navigation.
    assert "data-report" in html
    # Sidebar brand list carries counts (the fixture has 1 Example, 1 Other,
    # 2 reports total).
    assert "Example" in html
    assert "<span>1</span>" in html
    assert "<span>2</span>" in html


def test_report_fragment_has_no_chrome(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    rel = "Example/sender_at_example_com/2026-07-21_1000_Security.md"
    fragment = client.get(f"/report/{rel}?fragment=1").get_data(as_text=True)
    assert "Security alert" in fragment
    assert "theme-picker" not in fragment
    assert "Read-only viewer" not in fragment
    assert "Open full page" in fragment
    # The full page still carries the chrome.
    full = client.get(f"/report/{rel}").get_data(as_text=True)
    assert "theme-picker" in full
    assert "Security alert" in full
    response = client.get("/reports", query_string={"q": "newsletter"})
    assert b"Weekly newsletter" in response.data
    assert b"Security alert" not in response.data
    response = client.get("/reports", query_string={"brand": "Other"})
    assert b"Weekly newsletter" in response.data
    assert b"Security alert" not in response.data


def test_report_renders_markdown_and_raw(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    rel = "Example/sender_at_example_com/2026-07-21_1000_Security.md"
    response = client.get(f"/report/{rel}")
    assert response.status_code == 200
    assert b"Security alert: meeting invite" in response.data
    assert b"<h1>Hello</h1>" in response.data
    assert b"View raw Markdown" in response.data
    response = client.get(f"/raw/{rel}")
    assert response.status_code == 200
    assert response.mimetype == "text/plain"
    assert b"# Hello" in response.data


def test_report_404_and_traversal_blocked(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    assert client.get("/report/Example/nope.md").status_code == 404
    # A non-Markdown file inside exports is not served as a report.
    assert client.get("/report/labels/labels.json").status_code == 404
    # Dot-dot segments must not escape the exports directory.
    assert client.get("/report/%2E%2E%2Flabels%2Flabels.json").status_code == 404
    assert client.get("/report/..%2F..%2Fsecret.md").status_code == 404


def test_labels_page_and_missing_inventory(tmp_path: Path, exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/labels")
    assert response.status_code == 200
    assert b"INBOX" in response.data
    assert b"42" in response.data
    empty = create_app(tmp_path / "no-exports").test_client()
    response = empty.get("/labels")
    assert response.status_code == 200
    assert b"No label inventory found" in response.data


def test_calendar_page(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    response = client.get("/calendar")
    assert response.status_code == 200
    assert b"Fictional Calendar" in response.data
    assert b"Fictional Standup" in response.data
    assert b"Daily sync" in response.data


def test_empty_exports_dir_home(tmp_path: Path) -> None:
    client = create_app(tmp_path / "no-exports").test_client()
    response = client.get("/")
    assert response.status_code == 200
    assert b"No exports found yet" in response.data


def test_serve_cli_help_and_bad_port() -> None:
    assert runner.invoke(app, ["serve", "--help"]).exit_code == 0
    assert runner.invoke(app, ["serve", "--port", "70000"]).exit_code != 0
    assert runner.invoke(app, ["serve", "--port", "65536"]).exit_code != 0


def test_pick_port_returns_preferred_when_free() -> None:
    import socket

    from gmail_toolkit.cli.serve import _pick_port

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    assert _pick_port(free) == free


def test_pick_port_falls_back_when_taken() -> None:
    import socket

    from gmail_toolkit.cli.serve import _pick_port

    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        taken = held.getsockname()[1]
        picked = _pick_port(taken)
        assert picked != taken
        assert 1 <= picked <= 65535
        # The fallback port is actually free.
        with socket.socket() as check:
            check.bind(("127.0.0.1", picked))


def test_pick_port_zero_picks_free() -> None:
    import socket

    from gmail_toolkit.cli.serve import _pick_port

    picked = _pick_port(0)
    assert 1 <= picked <= 65535
    with socket.socket() as check:
        check.bind(("127.0.0.1", picked))


def test_serve_falls_back_when_port_in_use(tmp_path: Path) -> None:
    import socket
    from unittest.mock import MagicMock, patch

    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        taken = held.getsockname()[1]
        mock_app = MagicMock()
        with patch("gmail_toolkit.cli.serve.create_app", return_value=mock_app):
            result = runner.invoke(
                app,
                ["serve", "--exports-dir", str(tmp_path), "--port", str(taken)],
            )
        assert result.exit_code == 0
        assert f"Port {taken} is in use" in result.output
        _, kwargs = mock_app.run.call_args
        assert kwargs["host"] == "127.0.0.1"
        assert kwargs["port"] != taken
        assert 1 <= kwargs["port"] <= 65535
        assert f"Viewer: http://127.0.0.1:{kwargs['port']}" in result.output


def _indexed_exports(tmp_path: Path, count: int = 150) -> Path:
    """Reports with distinct instants and alternating brands, indexed."""
    from datetime import datetime, timedelta, timezone

    from gmail_toolkit import index_db
    from gmail_toolkit.process_email import EmailData, generate_forensic_markdown

    root = tmp_path / "exports"
    base = datetime(2026, 7, 1, tzinfo=timezone.utc)
    for i in range(count):
        brand = "Example" if i % 2 == 0 else "Other"
        sender_dir = root / brand / "sender_at_example_com"
        sender_dir.mkdir(parents=True, exist_ok=True)
        data: EmailData = {
            "id": f"idx-{i}",
            "gmail_id": None,
            "subject": f"Report {i:03d}",
            "sender": "Fictional Sender <sender@example.com>",
            "date": base + timedelta(hours=i),
            "body_html": "",
            "body_plain": f"body {i}",
            "headers": {
                "subject": f"Report {i:03d}",
                "from": "Fictional Sender <sender@example.com>",
                "to": "recipient@example.com",
            },
            "raw_json": {},
        }
        (sender_dir / f"Report{i:03d}.md").write_text(
            generate_forensic_markdown(data, brand), encoding="utf-8"
        )
    index_db.build_index(root)
    return root


def test_reports_paginated_from_index(tmp_path: Path) -> None:
    root = _indexed_exports(tmp_path)
    client = create_app(root).test_client()
    response = client.get("/reports")
    assert response.status_code == 200
    assert b"Page 1 of 2" in response.data
    assert b"150 report(s)" in response.data
    # Newest first: Report 149 down to Report 050 on page 1.
    assert b"Report 149" in response.data
    assert b"Report 050" in response.data
    assert b"Report 049" not in response.data
    assert response.data.count(b"<tr>") == 101  # header + 100 rows
    response = client.get("/reports", query_string={"page": "2"})
    assert response.status_code == 200
    assert b"Page 2 of 2" in response.data
    assert b"Report 049" in response.data
    assert b"Report 000" in response.data
    assert b"Report 050" not in response.data
    assert response.data.count(b"<tr>") == 51  # header + 50 rows


def test_reports_index_filters_and_page_clamping(tmp_path: Path) -> None:
    root = _indexed_exports(tmp_path)
    client = create_app(root).test_client()
    response = client.get("/reports", query_string={"brand": "Example"})
    assert b"Page 1 of 1" in response.data
    assert b"75 report(s)" in response.data
    assert b"Report 148" in response.data
    assert b"Report 149" not in response.data
    response = client.get("/reports", query_string={"q": "Report 149"})
    assert b"Report 149" in response.data
    assert b"Report 148" not in response.data
    # Out-of-range and invalid pages clamp instead of rendering empty.
    response = client.get("/reports", query_string={"page": "99"})
    assert b"Page 2 of 2" in response.data
    response = client.get("/reports", query_string={"page": "nonsense"})
    assert b"Page 1 of 2" in response.data


def test_reports_sorts_from_index(tmp_path: Path) -> None:
    import re

    root = _indexed_exports(tmp_path, count=4)
    client = create_app(root).test_client()

    def subjects(query: dict[str, str]) -> list[int]:
        response = client.get("/reports", query_string=query)
        assert response.status_code == 200
        return [int(match) for match in re.findall(rb"Report (\d{3})", response.data)]

    # Default is newest first.
    assert subjects({}) == [3, 2, 1, 0]
    assert subjects({"sort": "date_desc"}) == [3, 2, 1, 0]
    assert subjects({"sort": "date_asc"}) == [0, 1, 2, 3]
    assert subjects({"sort": "subject_asc"}) == [0, 1, 2, 3]
    assert subjects({"sort": "subject_desc"}) == [3, 2, 1, 0]
    # Brand sorts group by brand, newest first within each brand.
    assert subjects({"sort": "brand_asc"}) == [2, 0, 3, 1]
    assert subjects({"sort": "brand_desc"}) == [3, 1, 2, 0]
    # An unknown sort falls back to the default instead of erroring.
    assert subjects({"sort": "bogus"}) == [3, 2, 1, 0]


def test_reports_sort_pager_preserves_sort(tmp_path: Path) -> None:
    root = _indexed_exports(tmp_path)
    client = create_app(root).test_client()
    response = client.get("/reports", query_string={"sort": "subject_asc", "page": "2"})
    assert response.status_code == 200
    assert b"Page 2 of 2" in response.data
    assert b"Report 100" in response.data
    assert b"Report 149" in response.data
    assert b"sort=subject_asc" in response.data


def test_reports_sort_arrow_on_active_column(tmp_path: Path) -> None:
    root = _indexed_exports(tmp_path, count=4)
    client = create_app(root).test_client()
    response = client.get("/reports", query_string={"sort": "sender_asc"})
    assert response.status_code == 200
    # The active column shows the direction and links to the opposite.
    assert "Sender ▲".encode() in response.data
    assert b"sort=sender_desc" in response.data
    # An inactive column links to its default direction, with no arrow.
    assert b"sort=date_desc" in response.data
    assert "Date ▲".encode() not in response.data
    assert "Date ▼".encode() not in response.data


def test_reports_sorts_without_index(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    # Default is newest first: Security alert (Jul 21) before Weekly
    # newsletter (Jul 20).
    response = client.get("/reports")
    assert response.status_code == 200
    assert response.data.index(b"Security alert") < response.data.index(
        b"Weekly newsletter"
    )
    # Sender ascending puts Another Sender first.
    response = client.get("/reports", query_string={"sort": "sender_asc"})
    assert response.data.index(b"Weekly newsletter") < response.data.index(
        b"Security alert"
    )
    # Sender descending puts Fictional Sender first.
    response = client.get("/reports", query_string={"sort": "sender_desc"})
    assert response.data.index(b"Security alert") < response.data.index(
        b"Weekly newsletter"
    )
    # Date ascending puts the older report first.
    response = client.get("/reports", query_string={"sort": "date_asc"})
    assert response.data.index(b"Weekly newsletter") < response.data.index(
        b"Security alert"
    )
    # An unknown sort falls back to the default.
    response = client.get("/reports", query_string={"sort": "bogus"})
    assert response.data.index(b"Security alert") < response.data.index(
        b"Weekly newsletter"
    )


def test_small_tables_are_sortable(exports_dir: Path) -> None:
    client = create_app(exports_dir).test_client()
    for path in ("/labels", "/senders", "/brands", "/dates"):
        response = client.get(path)
        assert response.status_code == 200
        assert b'class="labels sortable"' in response.data
    response = client.get("/calendar")
    assert response.status_code == 200
    assert b'class="sortable"' in response.data
    # The reports grid is paginated, so it sorts server-side: its
    # table carries no sortable class. (The sorter script itself lives
    # in the base template, so it appears on every page.)
    response = client.get("/reports")
    assert b'class="sortable"' not in response.data
    assert b"table.sortable" in response.data


def test_home_counts_from_index(tmp_path: Path) -> None:
    root = _indexed_exports(tmp_path)
    client = create_app(root).test_client()
    response = client.get("/")
    assert response.status_code == 200
    assert b"150 report(s)" in response.data
    assert b"1 sender(s)" in response.data
    assert b"2 brand(s)" in response.data


def test_index_not_created_or_modified(tmp_path: Path, exports_dir: Path) -> None:
    import hashlib

    # No index: browsing must not create one.
    client = create_app(exports_dir).test_client()
    assert client.get("/reports").status_code == 200
    assert not (exports_dir / "index.db").exists()
    # With an index: browsing must not modify it.
    root = _indexed_exports(tmp_path)
    db = root / "index.db"
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    client = create_app(root).test_client()
    assert client.get("/").status_code == 200
    assert client.get("/reports").status_code == 200
    assert client.get("/reports", query_string={"page": "2"}).status_code == 200
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert not (root / "index.db-wal").exists()
    assert not (root / "index.db-shm").exists()


def test_corrupt_or_empty_index_falls_back(tmp_path: Path, exports_dir: Path) -> None:
    import sqlite3

    (exports_dir / "index.db").write_bytes(b"not a database")
    client = create_app(exports_dir).test_client()
    response = client.get("/reports")
    assert response.status_code == 200
    assert b"Security alert" in response.data
    assert b"Weekly newsletter" in response.data
    # A real database with no messages table also falls back.
    db = tmp_path / "exports2" / "index.db"
    db.parent.mkdir(parents=True)
    sqlite3.connect(db).close()
    (tmp_path / "exports2" / "Example").mkdir(parents=True)
    (tmp_path / "exports2" / "Example" / "r.md").write_text(_REPORT_1, encoding="utf-8")
    client = create_app(tmp_path / "exports2").test_client()
    response = client.get("/reports")
    assert response.status_code == 200
    assert b"Security alert" in response.data


def test_index_without_date_utc(tmp_path: Path) -> None:
    import sqlite3

    root = _indexed_exports(tmp_path)
    connection = sqlite3.connect(root / "index.db")
    # A genuine pre-v6 database never had the date_utc index, so drop
    # it before dropping the column it depends on.
    connection.execute("DROP INDEX IF EXISTS idx_messages_date_utc")
    connection.execute("ALTER TABLE messages DROP COLUMN date_utc")
    connection.commit()
    connection.close()
    client = create_app(root).test_client()
    response = client.get("/reports")
    assert response.status_code == 200
    assert b"Page 1 of 2" in response.data
    assert b"Report 149" in response.data


def test_labels_page_hides_redundant_columns(tmp_path: Path) -> None:
    """A from-takeout inventory (id == name, no unread counts) hides
    the ID and Unread columns instead of repeating / blanking them."""
    root = tmp_path / "exports"
    (root / "labels").mkdir(parents=True)
    (root / "labels" / "labels.json").write_text(
        json.dumps(
            [
                {
                    "id": "INBOX",
                    "name": "INBOX",
                    "type": "system",
                    "messagesTotal": 42,
                    "messagesUnread": None,
                },
                {
                    "id": '"Rogers, Inc" <a@example.com>',
                    "name": '"Rogers, Inc" <a@example.com>',
                    "type": "user",
                    "messagesTotal": 7,
                    "messagesUnread": None,
                },
            ]
        ),
        encoding="utf-8",
    )
    response = create_app(root).test_client().get("/labels")
    assert response.status_code == 200
    assert b"<th>ID</th>" not in response.data
    assert b"<th>Unread</th>" not in response.data
    assert b"<th>Name</th>" in response.data
    assert b"Filter by name" in response.data
    assert b"2 label(s)" in response.data


def test_labels_page_shows_id_and_unread_when_real(exports_dir: Path) -> None:
    """An inventory with real IDs and unread counts keeps both columns."""
    response = create_app(exports_dir).test_client().get("/labels")
    assert response.status_code == 200
    assert b"<th>ID</th>" in response.data
    assert b'<th class="num">Unread</th>' in response.data
    assert b"Label_1" in response.data


_EML_HTML = (
    "From: Fictional Sender <sender@example.com>\n"
    "Subject: HTML preview test\n"
    "Date: Tue, 21 Jul 2026 10:00:00 -0400\n"
    'Content-Type: multipart/alternative; boundary="BOUNDARY"\n'
    "\n"
    "--BOUNDARY\n"
    'Content-Type: text/plain; charset="utf-8"\n'
    "\n"
    "Plain text body.\n"
    "--BOUNDARY\n"
    'Content-Type: text/html; charset="utf-8"\n'
    "\n"
    "<html><head><style>p { color: red; }</style>"
    "<script>alert('xss');</script></head>"
    '<body><h1 style="color: blue;">Hello</h1>'
    '<p onclick="alert(1)">Click me</p>'
    '<img src="https://tracker.example/pixel.gif" width="1" height="1">'
    '<a href="https://example.com">link</a></body></html>\n'
    "--BOUNDARY--\n"
)

_EML_PLAIN = (
    "From: Fictional Sender <sender@example.com>\n"
    "Subject: Plain only\n"
    "Date: Tue, 21 Jul 2026 10:00:00 -0400\n"
    'Content-Type: text/plain; charset="utf-8"\n'
    "\n"
    "Plain text body.\n"
)

_REPORT_PREVIEW = """---
Brand: Example
Sender: Fictional Sender <sender@example.com>
ToolkitVersion: 2.3.0
Date: '2026-07-21 10:00:00'
Timezone: '-0400'
Subject: 'HTML preview test'
MessageID: msg-preview
Type: Newsletter
Scope: Bulk
RawFile: preview-test.eml
---

# HTML preview test
"""


def _preview_exports(tmp_path: Path) -> Path:
    """Reports for the HTML preview: one with a saved .eml, one
    without, one whose .eml is missing, one plain-text only."""
    root = tmp_path / "exports"
    d = root / "Example" / "sender_at_example_com"
    d.mkdir(parents=True)
    (d / "2026-07-21_1000_Preview.md").write_text(_REPORT_PREVIEW, encoding="utf-8")
    (d / "preview-test.eml").write_text(_EML_HTML, encoding="utf-8")
    (d / "2026-07-21_1001_NoEml.md").write_text(_REPORT_1, encoding="utf-8")
    missing = (
        _REPORT_PREVIEW.replace(
            "Subject: 'HTML preview test'", "Subject: 'Missing eml'"
        )
        .replace("MessageID: msg-preview", "MessageID: msg-missing")
        .replace("RawFile: preview-test.eml", "RawFile: gone.eml")
    )
    (d / "2026-07-21_1002_Missing.md").write_text(missing, encoding="utf-8")
    plain = _REPORT_PREVIEW.replace(
        "Subject: 'HTML preview test'", "Subject: 'Plain only'"
    ).replace("MessageID: msg-preview", "MessageID: msg-plain")
    (d / "2026-07-21_1003_Plain.md").write_text(
        plain.replace("RawFile: preview-test.eml", "RawFile: plain-only.eml"),
        encoding="utf-8",
    )
    (d / "plain-only.eml").write_text(_EML_PLAIN, encoding="utf-8")
    return root


def test_preview_returns_sanitized_html(tmp_path: Path) -> None:
    root = _preview_exports(tmp_path)
    client = create_app(root).test_client()
    response = client.get(
        "/preview/Example/sender_at_example_com/2026-07-21_1000_Preview.md"
    )
    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
    )
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    html = response.get_data(as_text=True)
    # Active content is stripped; layout and inline style survive.
    assert "<script" not in html
    assert "alert(" not in html
    assert "<style" not in html
    assert "onclick" not in html
    assert 'style="color: blue;"' in html
    assert "Hello" in html
    # The tracking pixel is replaced by a grey placeholder box (the
    # CSP, not the sanitizer, is what stops it loading), and links
    # stay clickable.
    assert "https://tracker.example/pixel.gif" not in html
    assert "background: #e3e3e3" in html
    assert "pixel.gif" in html
    assert 'href="https://example.com"' in html


def test_preview_no_eml(tmp_path: Path) -> None:
    root = _preview_exports(tmp_path)
    client = create_app(root).test_client()
    response = client.get(
        "/preview/Example/sender_at_example_com/2026-07-21_1001_NoEml.md"
    )
    assert response.status_code == 200
    assert b"No original HTML was saved" in response.data
    assert b"--save-eml" in response.data
    assert response.headers["Content-Security-Policy"].startswith("default-src 'none'")


def test_preview_missing_eml_and_plain_only(tmp_path: Path) -> None:
    root = _preview_exports(tmp_path)
    client = create_app(root).test_client()
    response = client.get(
        "/preview/Example/sender_at_example_com/2026-07-21_1002_Missing.md"
    )
    assert response.status_code == 200
    assert b"saved .eml for this report is missing" in response.data
    response = client.get(
        "/preview/Example/sender_at_example_com/2026-07-21_1003_Plain.md"
    )
    assert response.status_code == 200
    assert b"no HTML part" in response.data
    # A report that is not there at all is still a 404.
    assert client.get("/preview/Example/nope.md").status_code == 404


def test_report_page_opens_preview_in_modal(tmp_path: Path) -> None:
    root = _preview_exports(tmp_path)
    client = create_app(root).test_client()
    html = client.get(
        "/report/Example/sender_at_example_com/2026-07-21_1000_Preview.md"
    ).get_data(as_text=True)
    assert "<h2>Original HTML</h2>" in html
    # The preview opens in a modal dialog, not an inline iframe.
    assert 'id="preview-dialog"' in html
    assert "Open preview" in html
    assert (
        '<iframe sandbox src="/preview/Example/sender_at_example_com/'
        '2026-07-21_1000_Preview.md"' in html
    )
    html = client.get(
        "/report/Example/sender_at_example_com/2026-07-21_1001_NoEml.md"
    ).get_data(as_text=True)
    assert 'id="preview-dialog"' not in html
    assert "<iframe" not in html
    assert "No original HTML was saved" in html
    # The inspector fragment opens the preview in its own modal dialog.
    html = client.get(
        "/report/Example/sender_at_example_com/2026-07-21_1000_Preview.md",
        query_string={"fragment": "1"},
    ).get_data(as_text=True)
    assert 'id="inspector-preview-dialog"' in html
    assert "Original HTML" in html
    assert (
        '<iframe sandbox src="/preview/Example/sender_at_example_com/'
        '2026-07-21_1000_Preview.md"' in html
    )
    assert "/preview/Example/sender_at_example_com/" in html


_INLINE_EML = (
    "From: Fictional Sender <sender@example.com>\n"
    "Subject: Inline preview test\n"
    "Date: Tue, 21 Jul 2026 10:00:00 -0400\n"
    'Content-Type: multipart/related; boundary="REL"\n'
    "\n"
    "--REL\n"
    'Content-Type: text/html; charset="utf-8"\n'
    "\n"
    '<html><body><img src="cid:logo.png@01DB" alt="Logo" width="100" height="50">'
    '<img src="https://tracker.example/pixel.gif" width="1" height="1">'
    "</body></html>\n"
    "--REL\n"
    "Content-Type: image/png\n"
    "Content-Transfer-Encoding: base64\n"
    "Content-ID: <logo.png@01DB>\n"
    "\n"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==\n"
    "--REL--\n"
)


def test_preview_resolves_cid_images(tmp_path: Path) -> None:
    root = _preview_exports(tmp_path)
    d = root / "Example" / "sender_at_example_com"
    report = _REPORT_PREVIEW.replace(
        "Subject: 'HTML preview test'", "Subject: 'Inline preview test'"
    ).replace("MessageID: msg-preview", "MessageID: msg-inline")
    (d / "2026-07-21_1004_Inline.md").write_text(
        report.replace("RawFile: preview-test.eml", "RawFile: inline-test.eml"),
        encoding="utf-8",
    )
    (d / "inline-test.eml").write_text(_INLINE_EML, encoding="utf-8")
    client = create_app(root).test_client()
    response = client.get(
        "/preview/Example/sender_at_example_com/2026-07-21_1004_Inline.md"
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    # The embedded image resolves to a data: URI; the external pixel
    # becomes a grey placeholder box.
    assert "data:image/png;base64," in html
    assert "cid:logo.png" not in html
    assert "background: #e3e3e3" in html
    assert "pixel.gif" in html


def test_index_date_summary(tmp_path: Path) -> None:
    """The home page summary: day count and the range over dated days."""
    from gmail_toolkit.viewer import _index_date_summary, _index_state

    root = _indexed_exports(tmp_path)
    state = _index_state(root)
    assert state is not None
    connection, has_epoch = state
    try:
        day_count, oldest, newest = _index_date_summary(connection, has_epoch)
    finally:
        connection.close()
    # 150 hourly reports from 2026-07-01 span seven days, none undated.
    assert day_count == 7
    assert oldest == "2026-07-01"
    assert newest == "2026-07-07"


def test_index_date_summary_counts_undated_but_excludes_it_from_range(
    tmp_path: Path,
) -> None:
    """An undated report counts as a day but does not move the range."""
    from gmail_toolkit import index_db
    from gmail_toolkit.viewer import _index_date_summary, _index_state

    root = _indexed_exports(tmp_path)
    (root / "Example" / "sender_at_example_com" / "nodate.md").write_text(
        _REPORT_NO_DATE, encoding="utf-8"
    )
    index_db.update_index(root)
    state = _index_state(root)
    assert state is not None
    connection, has_epoch = state
    try:
        day_count, oldest, newest = _index_date_summary(connection, has_epoch)
    finally:
        connection.close()
    assert day_count == 8
    assert oldest == "2026-07-01"
    assert newest == "2026-07-07"


def test_home_page_shows_day_count_and_range(tmp_path: Path) -> None:
    root = _indexed_exports(tmp_path)
    client = create_app(root).test_client()
    html = client.get("/").get_data(as_text=True)
    assert "7 day(s)" in html
    assert "2026-07-01 to 2026-07-07" in html


def test_home_page_uses_cached_summary(tmp_path: Path) -> None:
    """The home page reads the cached aggregates, not live scans."""
    root = _indexed_exports(tmp_path)
    client = create_app(root).test_client()
    html = client.get("/").get_data(as_text=True)
    assert "150 report(s)" in html
    assert "7 day(s)" in html
    assert "2026-07-01 to 2026-07-07" in html


def test_home_page_falls_back_without_cached_summary(tmp_path: Path) -> None:
    """An index built before the summary still renders, computed live."""
    import sqlite3

    root = _indexed_exports(tmp_path)
    connection = sqlite3.connect(root / "index.db")
    connection.execute("DELETE FROM meta WHERE key = 'home_summary'")
    connection.commit()
    connection.close()
    client = create_app(root).test_client()
    html = client.get("/").get_data(as_text=True)
    assert "150 report(s)" in html
    assert "7 day(s)" in html
    assert "2026-07-01 to 2026-07-07" in html
