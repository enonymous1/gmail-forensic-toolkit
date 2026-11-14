"""Deal extractor tests: Slickdeals digest parsing and the CLI command.

Every deal, store, and link here is invented — the real digest the
shape was verified against stays out of the test tree.
"""

from __future__ import annotations

import csv
import json
from email.message import EmailMessage
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gmail_toolkit.cli.main import app
from gmail_toolkit.deals_extract import (
    DEFAULT_SENDERS,
    UnreadableEmlError,
    deals_output_paths,
    extract_deals_from_exports,
    extract_plain_text,
    parse_slickdeals_plain,
    parser_for_sender,
    write_deals_csv,
    write_deals_json,
)

runner = CliRunner()

_DIGEST_PLAIN = """Discover today's fictional deals before they're gone!

Today's Top Deal

Reveal the Deal!

https://example.com/top-deal

Fictional Outfitters
Acme Trail Runner Shoes (2 Colors)

from $49.99

$129.99

42

View Deal

https://links.example.com/z/deal-one

Northwind Traders
Acme Widget Pro 2000

$25

$49.99

17

View Deal

https://links.example.com/z/deal-two

A New Fictional Event

View The Sift

https://example.com/sift

Acme Corp
Acme Big-Screen Television 65-inch

$1,299.99

$1,999.99

95

View Deal

https://links.example.com/z/deal-four

Acme Corp
Acme Coffee Maker Deluxe

$89.50

$120.00

88

View Deal

[See All Of Today's Deals](https://example.com/all)
"""

_BROKEN_PLAIN = """Fictional Outfitters
Acme Broken Deal

$10

View Deal

https://links.example.com/z/broken
"""


def _crlf(text: str) -> str:
    return text.replace("\n", "\r\n")


def _make_eml(
    *,
    sender: str = "Slickdeals <deals@d.slickdeals.net>",
    plain: str | None = None,
    html: str = "<html><body>Fictional digest</body></html>",
    message_id: str = "<fictional-1@example.com>",
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "recipient@example.com"
    message["Date"] = "Tue, 10 Nov 2026 21:02:32 +0000"
    message["Subject"] = "Fictional deals digest"
    message["Message-ID"] = message_id
    if plain is None:
        message.set_content(html, subtype="html")
    else:
        message.set_content(plain)
        message.add_alternative(html, subtype="html")
    return message.as_bytes()


def _write_report(
    path: Path,
    *,
    sender: str,
    date: str = "2026-11-10 21:02:32",
    message_id: str = "<fictional-1@example.com>",
    raw_file: str = "",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        "Brand: Slickdeals\n"
        f"Sender: {sender}\n"
        f"Date: '{date}'\n"
        "Timezone: UTC\n"
        "Subject: Fictional deals digest\n"
        f"MessageID: {message_id}\n"
        f'RawFile: "{raw_file}"\n'
        "---\n"
        "\n"
        "Fictional digest body\n",
        encoding="utf-8",
    )


def _build_exports(tmp_path: Path) -> Path:
    """Two Slickdeals reports, one other-sender report, one with no .eml."""
    exports = tmp_path / "exports"
    # Digest with four deals (one without a link), CRLF like the real mail.
    stem = exports / "Slickdeals" / "2026-11-10_2102_Fictional_Digest"
    _write_report(
        stem.with_suffix(".md"),
        sender="Slickdeals <deals@d.slickdeals.net>",
        raw_file="2026-11-10_2102_Fictional_Digest.eml",
    )
    stem.with_suffix(".eml").write_bytes(_make_eml(plain=_crlf(_DIGEST_PLAIN)))
    # Second Slickdeals address, HTML-only: no plain part.
    stem2 = exports / "Slickdeals" / "2026-11-11_0900_Fictional_Digest"
    _write_report(
        stem2.with_suffix(".md"),
        sender="Slickdeals <deals@da.slickdeals.net>",
        date="2026-11-11 09:00:00",
        message_id="<fictional-2@example.com>",
        raw_file="2026-11-11_0900_Fictional_Digest.eml",
    )
    stem2.with_suffix(".eml").write_bytes(_make_eml(plain=None))
    # Slickdeals report with no saved .eml.
    stem3 = exports / "Slickdeals" / "2026-11-12_0900_Fictional_Digest"
    _write_report(
        stem3.with_suffix(".md"),
        sender="Slickdeals <deals@d.slickdeals.net>",
        date="2026-11-12 09:00:00",
        message_id="<fictional-3@example.com>",
        raw_file="2026-11-12_0900_Fictional_Digest.eml",
    )
    # Another sender's digest-shaped mail: never matched.
    stem4 = exports / "OtherBrand" / "2026-11-10_2102_Other_Digest"
    _write_report(
        stem4.with_suffix(".md"),
        sender="Other Deals <deals@other.example>",
        message_id="<fictional-4@example.com>",
        raw_file="2026-11-10_2102_Other_Digest.eml",
    )
    stem4.with_suffix(".eml").write_bytes(
        _make_eml(
            sender="Other Deals <deals@other.example>",
            plain=_DIGEST_PLAIN,
            message_id="<fictional-4@example.com>",
        )
    )
    return exports


def test_parse_standard_from_and_plain_price_variants() -> None:
    deals, unparsed = parse_slickdeals_plain(_DIGEST_PLAIN)
    assert unparsed == 0
    assert [(deal.store, deal.title) for deal in deals] == [
        ("Fictional Outfitters", "Acme Trail Runner Shoes (2 Colors)"),
        ("Northwind Traders", "Acme Widget Pro 2000"),
        ("Acme Corp", "Acme Big-Screen Television 65-inch"),
        ("Acme Corp", "Acme Coffee Maker Deluxe"),
    ]
    assert deals[0].deal_price == "49.99"  # "from $49.99"
    assert deals[0].list_price == "129.99"
    assert deals[0].score == 42
    assert deals[0].link == "https://links.example.com/z/deal-one"
    assert deals[1].deal_price == "25"  # plain "$25", no "from"
    assert deals[2].deal_price == "1299.99"  # thousands comma stripped
    assert deals[2].list_price == "1999.99"


def test_parse_trailing_block_without_link_kept() -> None:
    # The last deal's "View Deal" is followed by the "See All" link,
    # not a deal link — the deal is kept with an empty link, not dropped.
    deals, unparsed = parse_slickdeals_plain(_DIGEST_PLAIN)
    assert unparsed == 0
    last = deals[-1]
    assert last.title == "Acme Coffee Maker Deluxe"
    assert last.deal_price == "89.50"
    assert last.list_price == "120.00"
    assert last.score == 88
    assert last.link == ""


def test_parse_header_and_footer_sections_are_not_deals() -> None:
    # "Today's Top Deal / Reveal the Deal!" and "View The Sift"
    # carry no prices, so they match nothing and count nothing.
    deals, unparsed = parse_slickdeals_plain(_DIGEST_PLAIN)
    assert len(deals) == 4
    assert unparsed == 0


def test_parse_crlf_and_lf_agree() -> None:
    crlf_deals, crlf_unparsed = parse_slickdeals_plain(_crlf(_DIGEST_PLAIN))
    lf_deals, lf_unparsed = parse_slickdeals_plain(_DIGEST_PLAIN)
    assert crlf_deals == lf_deals
    assert crlf_unparsed == lf_unparsed == 0


def test_parse_unparsed_view_deal_counted() -> None:
    # A block shaped like a deal but missing the list price and
    # score lines: no deal, one unparsed block.
    deals, unparsed = parse_slickdeals_plain(_BROKEN_PLAIN)
    assert deals == []
    assert unparsed == 1


def test_parse_no_deals_and_empty() -> None:
    assert parse_slickdeals_plain("Hello, no deals here.\n") == ([], 0)
    assert parse_slickdeals_plain("") == ([], 0)


def test_extract_plain_text_multipart_and_html_only(tmp_path: Path) -> None:
    eml = tmp_path / "multi.eml"
    eml.write_bytes(_make_eml(plain="Fictional plain body"))
    assert extract_plain_text(eml) == "Fictional plain body\n"
    html_only = tmp_path / "html.eml"
    html_only.write_bytes(_make_eml(plain=None))
    assert extract_plain_text(html_only) is None


def test_extract_plain_text_malformed_raises(tmp_path: Path) -> None:
    # A plain part declaring a charset Python does not know: decoding
    # it raises, and that reads as unreadable, not as "no plain part".
    # (Base64 sloppiness, by contrast, is tolerated by the email
    # package — invalid characters are ignored, not an error.)
    eml = tmp_path / "bad.eml"
    eml.write_bytes(
        b"From: Slickdeals <deals@d.slickdeals.net>\n"
        b'Content-Type: text/plain; charset="x-unknown-charset-zzz"\n'
        b"\n"
        b"hello\n"
    )
    with pytest.raises(UnreadableEmlError):
        extract_plain_text(eml)


def test_parser_for_sender() -> None:
    assert parser_for_sender("deals@d.slickdeals.net") is not None
    assert parser_for_sender("DEALS@DA.SLICKDEALS.NET") is not None
    assert parser_for_sender("deals@other.example") is None


def test_extract_deals_from_exports(tmp_path: Path) -> None:
    exports = _build_exports(tmp_path)
    deals, stats = extract_deals_from_exports(exports, DEFAULT_SENDERS)
    assert stats.reports == 4
    assert stats.matched == 3
    assert stats.no_eml == 1
    assert stats.no_plain_part == 1
    assert stats.unreadable == 0
    assert stats.deals == 4
    assert stats.deals_without_link == 1
    assert stats.unparsed_blocks == 0
    first = deals[0]
    assert first.store == "Fictional Outfitters"
    assert first.email_date == "2026-11-10 21:02:32"
    assert first.message_id == "<fictional-1@example.com>"
    assert first.report_path == "Slickdeals/2026-11-10_2102_Fictional_Digest.md"
    assert deals[-1].link == ""


def test_extract_deals_single_sender_filter(tmp_path: Path) -> None:
    exports = _build_exports(tmp_path)
    deals, stats = extract_deals_from_exports(exports, ["deals@da.slickdeals.net"])
    # Only the HTML-only report matches: no deals, one no-plain-part.
    assert stats.matched == 1
    assert stats.deals == 0
    assert stats.no_plain_part == 1
    assert deals == []


def test_deals_output_paths(tmp_path: Path) -> None:
    csv_path, json_path = deals_output_paths(
        tmp_path / "derived", DEFAULT_SENDERS, stamp="2026-11-13-172200"
    )
    assert csv_path == (
        tmp_path / "derived" / "deals" / "slickdeals-deals-2026-11-13-172200.csv"
    )
    assert json_path == (
        tmp_path / "derived" / "deals" / "slickdeals-deals-2026-11-13-172200.json"
    )
    custom_csv, _ = deals_output_paths(
        tmp_path / "derived", ["deals@other.example"], stamp="2026-11-13-172200"
    )
    assert custom_csv.name == "deals_at_other_example-deals-2026-11-13-172200.csv"


def test_write_deals_csv_and_json_round_trip(tmp_path: Path) -> None:
    exports = _build_exports(tmp_path)
    deals, _ = extract_deals_from_exports(exports, DEFAULT_SENDERS)
    csv_path = tmp_path / "deals.csv"
    json_path = tmp_path / "deals.json"
    assert write_deals_csv(deals, csv_path) == csv_path
    assert write_deals_json(deals, json_path) == json_path
    rows = list(csv.DictReader(csv_path.open(newline="", encoding="utf-8")))
    assert len(rows) == 4
    assert rows[0]["store"] == "Fictional Outfitters"
    assert rows[0]["deal_price"] == "49.99"
    assert rows[0]["score"] == "42"
    assert rows[3]["link"] == ""
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data[0]["title"] == "Acme Trail Runner Shoes (2 Colors)"
    assert data[0]["score"] == 42


def test_cli_extract_deals(tmp_path: Path) -> None:
    exports = _build_exports(tmp_path)
    result = runner.invoke(
        app, ["messages", "extract-deals", "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, result.output
    assert "4 deal(s) extracted (1 without a link)" in result.output
    assert "0 unparsed 'View Deal' block(s)" in result.output
    assert "1 without a saved .eml" in result.output
    assert "1 with no plain-text part" in result.output
    csv_files = list((tmp_path / "derived" / "deals").glob("slickdeals-deals-*.csv"))
    json_files = list((tmp_path / "derived" / "deals").glob("slickdeals-deals-*.json"))
    assert len(csv_files) == 1
    assert len(json_files) == 1
    rows = list(csv.DictReader(csv_files[0].open(newline="", encoding="utf-8")))
    assert len(rows) == 4
    assert rows[0]["message_id"] == "<fictional-1@example.com>"
    assert "deal(s) saved to" in result.output


def test_cli_extract_deals_unknown_sender(tmp_path: Path) -> None:
    exports = _build_exports(tmp_path)
    result = runner.invoke(
        app,
        [
            "messages",
            "extract-deals",
            "--exports-dir",
            str(exports),
            "--sender",
            "deals@other.example",
        ],
    )
    assert result.exit_code == 2
    assert "no deal parser for sender" in result.output
