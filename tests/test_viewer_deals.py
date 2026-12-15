"""Viewer /deals page: Flask test client against synthetic snapshots."""

from __future__ import annotations

import json
from pathlib import Path

from gmail_toolkit.viewer import create_app

_NEWER = "slickdeals-deals-2026-11-14-090000"
_OLDER = "slickdeals-deals-2026-11-13-181351"


def _deal(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "email_date": "2026-11-10 21:02:32",
        "store": "Fictional Store",
        "title": "Fictional Widget",
        "deal_price": "19.20",
        "list_price": "65.00",
        "score": 56,
        "link": "https://links.example.test/z/abc",
        "message_id": "<msg-1@example.test>",
        "report_path": "Slickdeals/deals_at_example_test/2026-11-10_2102_Digest.md",
    }
    row.update(overrides)
    return row


def _seed_deals(tmp_path: Path, snapshots: dict[str, list[dict[str, object]]]) -> Path:
    """Write *snapshots* ({stem: rows}) under derived/deals/; return exports root."""
    root = tmp_path / "exports"
    derived = tmp_path / "derived" / "deals"
    derived.mkdir(parents=True)
    for stem, rows in snapshots.items():
        (derived / f"{stem}.json").write_text(json.dumps(rows), encoding="utf-8")
    return root


def test_deals_latest_snapshot_is_default(tmp_path: Path) -> None:
    root = _seed_deals(
        tmp_path,
        {
            _NEWER: [_deal(title="Newer Widget")],
            _OLDER: [_deal(title="Older Widget")],
        },
    )
    response = create_app(root).test_client().get("/deals")
    assert response.status_code == 200
    assert b"Newer Widget" in response.data
    assert b"Older Widget" not in response.data
    assert b"2026-11-14 09:00:00" in response.data


def test_deals_snapshot_param_picks_older_run(tmp_path: Path) -> None:
    root = _seed_deals(
        tmp_path,
        {
            _NEWER: [_deal(title="Newer Widget")],
            _OLDER: [_deal(title="Older Widget")],
        },
    )
    response = create_app(root).test_client().get(f"/deals?snapshot={_OLDER}")
    assert response.status_code == 200
    assert b"Older Widget" in response.data
    assert b"Newer Widget" not in response.data


def test_deals_unknown_snapshot_falls_back_to_latest(tmp_path: Path) -> None:
    root = _seed_deals(tmp_path, {_NEWER: [_deal(title="Newer Widget")]})
    response = create_app(root).test_client().get("/deals?snapshot=no-such-run")
    assert response.status_code == 200
    assert b"Newer Widget" in response.data


def test_deals_old_location_fallback_with_warning(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    old = root / "deals"
    old.mkdir(parents=True)
    (old / f"{_OLDER}.json").write_text(
        json.dumps([_deal(title="Old Location Widget")]), encoding="utf-8"
    )
    response = create_app(root).test_client().get("/deals")
    assert response.status_code == 200
    assert b"Old Location Widget" in response.data
    assert b"old location" in response.data
    assert b"exports migrate" in response.data


def test_deals_no_snapshots_empty_state(tmp_path: Path) -> None:
    client = create_app(tmp_path / "no-exports").test_client()
    response = client.get("/deals")
    assert response.status_code == 200
    assert b"No deal snapshots found" in response.data
    assert b"gmail-toolkit messages extract-deals" in response.data


def test_deals_malformed_json_warns_but_picker_renders(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    derived = tmp_path / "derived" / "deals"
    derived.mkdir(parents=True)
    (derived / f"{_NEWER}.json").write_text("{not json", encoding="utf-8")
    (derived / f"{_OLDER}.json").write_text(
        json.dumps([_deal(title="Older Widget")]), encoding="utf-8"
    )
    client = create_app(root).test_client()
    response = client.get("/deals")
    assert response.status_code == 200
    assert b"Could not read" in response.data
    # The picker still lists the older run, and it can be selected.
    assert _OLDER.encode() in response.data
    assert b"This snapshot contains no deals" not in response.data
    response = client.get(f"/deals?snapshot={_OLDER}")
    assert response.status_code == 200
    assert b"Older Widget" in response.data


def test_deals_search_matches_store_and_title(tmp_path: Path) -> None:
    root = _seed_deals(
        tmp_path,
        {
            _NEWER: [
                _deal(title="Fictional Widget", store="Fictional Store"),
                _deal(title="Other Gadget", store="Another Store"),
            ]
        },
    )
    client = create_app(root).test_client()
    response = client.get("/deals?q=widget")
    assert b"Fictional Widget" in response.data
    assert b"Other Gadget" not in response.data
    response = client.get("/deals?q=ANOTHER")
    assert b"Other Gadget" in response.data
    assert b"Fictional Widget" not in response.data
    response = client.get("/deals?q=nothing-matches")
    assert b"No deals match" in response.data


def test_deals_store_filter_and_dropdown_counts(tmp_path: Path) -> None:
    root = _seed_deals(
        tmp_path,
        {
            _NEWER: [
                _deal(title="Widget One", store="Fictional Store"),
                _deal(title="Widget Two", store="Fictional Store"),
                _deal(title="Gadget One", store="Another Store"),
            ]
        },
    )
    client = create_app(root).test_client()
    response = client.get("/deals?store=Another%20Store")
    assert b"Gadget One" in response.data
    assert b"Widget One" not in response.data
    assert b"Fictional Store (2)" in response.data
    assert b"Another Store (1)" in response.data


def test_deals_savings_math_and_blank_when_unparseable(tmp_path: Path) -> None:
    root = _seed_deals(
        tmp_path,
        {
            _NEWER: [
                _deal(
                    title="Priced Widget",
                    deal_price="19.20",
                    list_price="65.00",
                ),
                _deal(
                    title="Unpriced Widget",
                    deal_price="Free",
                    list_price="65.00",
                ),
            ]
        },
    )
    response = create_app(root).test_client().get("/deals?sort=savings&dir=desc")
    assert response.status_code == 200
    assert b"$45.80" in response.data
    # The unpriced row shows its raw deal price and a blank savings
    # cell, never an invented number.
    assert b"Free" in response.data
    html = response.data.decode("utf-8")
    priced_at = html.index("Priced Widget")
    unpriced_at = html.index("Unpriced Widget")
    assert priced_at < unpriced_at


def test_deals_prices_sort_numerically_unparseable_last(tmp_path: Path) -> None:
    root = _seed_deals(
        tmp_path,
        {
            _NEWER: [
                _deal(title="Expensive", deal_price="1299.99", list_price="1499.99"),
                _deal(title="Cheap", deal_price="10", list_price="20"),
                _deal(title="Freebie", deal_price="Free", list_price="20"),
            ]
        },
    )
    response = create_app(root).test_client().get("/deals?sort=deal_price&dir=asc")
    html = response.data.decode("utf-8")
    assert html.index("Cheap") < html.index("Expensive") < html.index("Freebie")
    # ... and still last when the direction flips.
    response = create_app(root).test_client().get("/deals?sort=deal_price&dir=desc")
    html = response.data.decode("utf-8")
    assert html.index("Expensive") < html.index("Cheap") < html.index("Freebie")


def test_deals_all_sort_keys_return_200(tmp_path: Path) -> None:
    rows = [
        _deal(title="Banana Widget", store="Zeta Store", score=10),
        _deal(
            title="Apple Widget",
            store="Alpha Store",
            score=99,
            email_date="2026-11-09 08:00:00",
            deal_price="5.00",
            list_price="50.00",
        ),
    ]
    root = _seed_deals(tmp_path, {_NEWER: rows})
    client = create_app(root).test_client()
    for sort in (
        "date",
        "store",
        "title",
        "deal_price",
        "list_price",
        "savings",
        "score",
    ):
        response = client.get(f"/deals?sort={sort}&dir=asc")
        assert response.status_code == 200
        response = client.get(f"/deals?sort={sort}&dir=desc")
        assert response.status_code == 200
    response = client.get("/deals?sort=score&dir=desc")
    html = response.data.decode("utf-8")
    assert html.index("Apple Widget") < html.index("Banana Widget")
    response = client.get("/deals?sort=title&dir=asc")
    html = response.data.decode("utf-8")
    assert html.index("Apple Widget") < html.index("Banana Widget")


def test_deals_pagination(tmp_path: Path) -> None:
    rows = [
        _deal(title=f"Deal {number:03d}", email_date="2026-11-10 21:02:32")
        for number in range(1, 106)
    ]
    root = _seed_deals(tmp_path, {_NEWER: rows})
    client = create_app(root).test_client()
    page1 = client.get("/deals")
    assert page1.status_code == 200
    assert b"Page 1 of 2" in page1.data
    assert page1.data.count(b"<tr>") == 101  # header + 100 rows
    assert b"Deal 001" in page1.data
    assert b"Deal 101" not in page1.data
    page2 = client.get("/deals?page=2")
    assert page2.status_code == 200
    assert b"Page 2 of 2" in page2.data
    assert page2.data.count(b"<tr>") == 6  # header + 5 rows
    assert b"Deal 101" in page2.data
    assert b"Deal 001" not in page2.data
    # An out-of-range page clamps to the last page instead of empty.
    clamped = client.get("/deals?page=9")
    assert b"Page 2 of 2" in clamped.data


def test_deals_escapes_html_in_title(tmp_path: Path) -> None:
    root = _seed_deals(
        tmp_path,
        {_NEWER: [_deal(title="<script>alert(1)</script> Widget")]},
    )
    response = create_app(root).test_client().get("/deals")
    assert response.status_code == 200
    assert b"<script>alert(1)</script>" not in response.data
    assert b"&lt;script&gt;alert(1)&lt;/script&gt;" in response.data


def test_deals_nav_link_and_report_links(tmp_path: Path) -> None:
    root = _seed_deals(tmp_path, {_NEWER: [_deal()]})
    response = create_app(root).test_client().get("/deals")
    assert b'href="/deals"' in response.data
    assert (
        b'href="/report/Slickdeals/deals_at_example_test/2026-11-10_2102_Digest.md"'
        in response.data
    )
    assert b'target="_blank" rel="noopener noreferrer"' in response.data


def test_deals_empty_snapshot(tmp_path: Path) -> None:
    root = _seed_deals(tmp_path, {_NEWER: []})
    response = create_app(root).test_client().get("/deals")
    assert response.status_code == 200
    assert b"This snapshot contains no deals" in response.data
