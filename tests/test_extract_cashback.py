"""Tests for scripts/extract_cashback.py (offline; no live Gmail).

Fixtures are built from the four sample reports the user uploaded
(2023-03-09 + 2023-03-11 March pair, 2023-08-04 August pair): the
receipt sentences and payment sentences below are verbatim from
those reports, in plain-text form as a saved .eml would carry them.
"""

import csv
import importlib.util
import sys
from pathlib import Path

import pytest

from gmail_toolkit.deals_extract import UnreadableEmlError

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "extract_cashback.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("extract_cashback", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations via sys.modules[__module__],
    # so the module must be registered before exec_module runs.
    sys.modules["extract_cashback"] = module
    spec.loader.exec_module(module)
    return module


script = _load_script()

RECEIPT_MARCH_BODY = """Great job, we got your receipt!
You've successfully submitted your receipt for Target on 03/09/2023 for the following:
Pillsbury™ $1.0 saved
Big G Cereals $1.0 saved
There's more cash to be had! Check out more great offers."""

RECEIPT_AUGUST_BODY = """Great job, we got your receipt!
You've successfully submitted your receipt for Target on 08/04/2023 for the following:
FAST TWITCH® $1.0 saved
There's more cash to be had! Check out more great offers."""

PAYMENT_MARCH_BODY = (
    "Your cash back in the amount of $2.0 for your shopping trip to "
    "on 03/08/2023 is in your PayPal account.\n"
    "There's more cash to be had! Check out more great offers."
)

PAYMENT_AUGUST_BODY = (
    "Your cash back in the amount of $1.0 for your shopping trip to "
    "on 08/03/2023 is in your PayPal account.\n"
    "There's more cash to be had! Check out more great offers."
)

APP_NOTICE_BODY = """Our app will only be available for 1 more month!
Please update to the latest version of the Coupons.com app to keep
earning cash back on your receipts."""


def _eml(date: str, subject: str, message_id: str, body: str) -> bytes:
    text = f"""Date: {date}
Subject: {subject}
Message-ID: {message_id}
From: "Coupons.com" <no-reply@abmarketing01.com>
MIME-Version: 1.0
Content-Type: text/plain; charset="utf-8"

{body}"""
    return text.encode("utf-8")


def _write_eml(directory: Path, name: str, data: bytes) -> Path:
    path = directory / name
    path.write_bytes(data)
    return path


# --- receipt parsing ---


def test_parse_receipt_march_two_items() -> None:
    rows, matched = script.parse_cashback_plain(RECEIPT_MARCH_BODY)
    assert matched is True
    got = [
        (row.type, row.store, row.trip_date, row.product, row.amount) for row in rows
    ]
    assert got == [
        ("receipt", "Target", "2023-03-09", "Pillsbury™", "1.0"),
        ("receipt", "Target", "2023-03-09", "Big G Cereals", "1.0"),
    ]


def test_parse_receipt_august_one_item() -> None:
    rows, matched = script.parse_cashback_plain(RECEIPT_AUGUST_BODY)
    assert matched is True
    assert [(row.product, row.amount, row.trip_date) for row in rows] == [
        ("FAST TWITCH®", "1.0", "2023-08-04")
    ]


def test_parse_receipt_two_decimal_amounts() -> None:
    rows, matched = script.parse_cashback_plain(
        "You've successfully submitted your receipt for Target on "
        "03/09/2023 for the following:\n"
        "Beans, Rice $1.25 saved\n"
        "Olive Oil $12.50 saved"
    )
    assert matched is True
    assert [(row.product, row.amount) for row in rows] == [
        ("Beans, Rice", "1.25"),
        ("Olive Oil", "12.50"),
    ]


def test_parse_receipt_no_items() -> None:
    rows, matched = script.parse_cashback_plain(
        "You've successfully submitted your receipt for Target on "
        "03/09/2023 for the following:\n"
        "There's more cash to be had! Check out more great offers."
    )
    assert matched is True
    assert rows == []


def test_parse_receipt_wrapped_lines() -> None:
    rows, matched = script.parse_cashback_plain(
        """You've successfully submitted your receipt for Target on
03/09/2023 for the following:
Pillsbury™ $1.0 saved"""
    )
    assert matched is True
    assert [(row.product, row.trip_date) for row in rows] == [
        ("Pillsbury™", "2023-03-09")
    ]


def test_parse_receipt_curly_apostrophe() -> None:
    body = RECEIPT_AUGUST_BODY.replace("You've", "You’ve")
    rows, matched = script.parse_cashback_plain(body)
    assert matched is True
    assert [(row.product, row.amount) for row in rows] == [("FAST TWITCH®", "1.0")]


# --- payment parsing ---


def test_parse_payment_march_blank_store() -> None:
    rows, matched = script.parse_cashback_plain(PAYMENT_MARCH_BODY)
    assert matched is True
    assert len(rows) == 1
    row = rows[0]
    assert row.type == "payment"
    assert row.store == ""
    assert row.product == ""
    assert row.amount == "2.0"
    assert row.trip_date == "2023-03-08"


def test_parse_payment_august_blank_store() -> None:
    rows, matched = script.parse_cashback_plain(PAYMENT_AUGUST_BODY)
    assert matched is True
    assert [(row.store, row.amount, row.trip_date) for row in rows] == [
        ("", "1.0", "2023-08-03")
    ]


def test_parse_payment_with_store_present() -> None:
    rows, matched = script.parse_cashback_plain(
        "Your cash back in the amount of $12.50 for your shopping trip "
        "to Target on 04/01/2023 is in your PayPal account."
    )
    assert matched is True
    assert [(row.store, row.amount, row.trip_date) for row in rows] == [
        ("Target", "12.50", "2023-04-01")
    ]


def test_parse_app_notice_is_unparsed() -> None:
    rows, matched = script.parse_cashback_plain(APP_NOTICE_BODY)
    assert matched is False
    assert rows == []


# --- .eml reading ---


def test_read_eml_headers_and_plain() -> None:
    data = _eml(
        "Thu, 09 Mar 2023 16:24:58 +0000",
        "Great job, we got your receipt!",
        "<edQEfSPKTp-yzxt70-AgrQ@geopod-ismtpd-4>",
        RECEIPT_MARCH_BODY,
    )
    message = script.read_eml_from_bytes(data)
    assert message.email_date == "2023-03-09"
    assert message.subject == "Great job, we got your receipt!"
    assert message.message_id == "<edQEfSPKTp-yzxt70-AgrQ@geopod-ismtpd-4>"
    assert message.plain is not None
    assert "Pillsbury™ $1.0 saved" in message.plain


def test_read_eml_html_only_has_no_plain_part(tmp_path: Path) -> None:
    data = b"""Date: Thu, 09 Mar 2023 16:24:58 +0000
Subject: Great job, we got your receipt!
Message-ID: <html-only@example.com>
From: "Coupons.com" <no-reply@abmarketing01.com>
MIME-Version: 1.0
Content-Type: text/html; charset="utf-8"

<p>No plain part here.</p>
"""
    path = _write_eml(tmp_path, "html-only.eml", data)
    message = script.read_eml(path)
    assert message.plain is None
    assert message.subject == "Great job, we got your receipt!"


def test_read_eml_unreadable_charset(tmp_path: Path) -> None:
    data = b"""Date: Thu, 09 Mar 2023 16:24:58 +0000
Subject: Great job, we got your receipt!
Message-ID: <bad-charset@example.com>
From: "Coupons.com" <no-reply@abmarketing01.com>
MIME-Version: 1.0
Content-Type: text/plain; charset="not-a-charset"

Body text.
"""
    path = _write_eml(tmp_path, "bad-charset.eml", data)
    with pytest.raises(UnreadableEmlError):
        script.read_eml(path)


def test_email_iso_date_bad_or_missing() -> None:
    assert script._email_iso_date("") == ""
    assert script._email_iso_date("not a date") == ""


# --- end-to-end extraction ---


def _plant_sender_dir(directory: Path) -> Path:
    _write_eml(
        directory,
        "2023-03-09_1624_Great job, we got your receipt!.eml",
        _eml(
            "Thu, 09 Mar 2023 16:24:58 +0000",
            "Great job, we got your receipt!",
            "<edQEfSPKTp-yzxt70-AgrQ@geopod-ismtpd-4>",
            RECEIPT_MARCH_BODY,
        ),
    )
    (directory / "2023-03-09_1624_Great job, we got your receipt!.md").write_text(
        "---\nSubject: Great job, we got your receipt!\n---\n",
        encoding="utf-8",
    )
    _write_eml(
        directory,
        "2023-03-11_1710_You got paid! See your cash back.eml",
        _eml(
            "Sat, 11 Mar 2023 17:10:40 +0000",
            "You got paid! See your cash back",
            "<h2sJSeahQFS4tVfDpnAgYg@geopod-ismtpd-12>",
            PAYMENT_MARCH_BODY,
        ),
    )
    _write_eml(
        directory,
        "2023-06-06_1434_Our App Will Only Be Available For 1 More Month!.eml",
        _eml(
            "Tue, 06 Jun 2023 14:34:00 +0000",
            "Our App Will Only Be Available For 1 More Month!",
            "<app-notice@example.com>",
            APP_NOTICE_BODY,
        ),
    )
    return directory


def test_extract_end_to_end(tmp_path: Path) -> None:
    sender_dir = _plant_sender_dir(tmp_path)
    rows, stats = script.extract_cashback(sender_dir)
    assert stats.eml_files == 3
    assert stats.receipt_rows == 2
    assert stats.payment_rows == 1
    assert stats.skipped == ["Our App Will Only Be Available For 1 More Month!"]
    assert [(row.type, row.product, row.amount) for row in rows] == [
        ("receipt", "Pillsbury™", "1.0"),
        ("receipt", "Big G Cereals", "1.0"),
        ("payment", "", "2.0"),
    ]
    assert rows[0].email_date == "2023-03-09"
    assert rows[0].message_id == "<edQEfSPKTp-yzxt70-AgrQ@geopod-ismtpd-4>"
    assert rows[0].report_path == str(
        sender_dir / "2023-03-09_1624_Great job, we got your receipt!.md"
    )
    # The payment has no .md beside it: the .eml path is the fallback.
    assert rows[2].report_path == str(
        sender_dir / "2023-03-11_1710_You got paid! See your cash back.eml"
    )


def test_extract_skips_unreadable_and_counts_it(tmp_path: Path) -> None:
    _plant_sender_dir(tmp_path)
    _write_eml(
        tmp_path,
        "bad-charset.eml",
        b"""Date: Thu, 09 Mar 2023 16:24:58 +0000
Subject: Great job, we got your receipt!
Message-ID: <bad-charset@example.com>
From: "Coupons.com" <no-reply@abmarketing01.com>
MIME-Version: 1.0
Content-Type: text/plain; charset="not-a-charset"

Body text.
""",
    )
    _, stats = script.extract_cashback(tmp_path)
    assert stats.eml_files == 4
    assert "bad-charset.eml (unreadable .eml)" in stats.skipped


# --- CSV writing ---


def test_write_csv_columns_order_and_quoting(tmp_path: Path) -> None:
    rows = [
        script.CashbackRow(
            type="receipt",
            store="Target",
            trip_date="2023-03-09",
            product="Beans, Rice",
            amount="1.25",
            email_date="2023-03-09",
            message_id="<msg-1@example.com>",
            report_path="2023-03-09_receipt.md",
        ),
        script.CashbackRow(
            type="payment",
            store="",
            trip_date="2023-03-08",
            product="",
            amount="2.0",
            email_date="2023-03-11",
            message_id="<msg-2@example.com>",
            report_path="2023-03-11_payment.md",
        ),
    ]
    out = tmp_path / "cashback.csv"
    assert script.write_cashback_csv(rows, out) == out
    text = out.read_text(encoding="utf-8")
    assert text.splitlines()[0] == ",".join(script.CASHBACK_FIELDS)
    assert '"Beans, Rice"' in text
    with out.open(newline="", encoding="utf-8") as handle:
        read_back = list(csv.DictReader(handle))
    assert read_back[0]["product"] == "Beans, Rice"
    assert read_back[0]["amount"] == "1.25"
    assert read_back[1]["store"] == ""
    assert read_back[1]["amount"] == "2.0"


# --- main() ---


def test_main_writes_csv_and_summary(tmp_path: Path, capsys) -> None:
    sender_dir = _plant_sender_dir(tmp_path)
    out = tmp_path / "out.csv"
    assert script.main(["--dir", str(sender_dir), "--output", str(out)]) == 0
    assert out.is_file()
    with out.open(newline="", encoding="utf-8") as handle:
        assert len(list(csv.DictReader(handle))) == 3
    captured = capsys.readouterr().out
    assert "3 .eml file(s) read" in captured
    assert "3 row(s) written (2 receipt, 1 payment)" in captured
    assert "1 message(s) skipped/unparsed:" in captured
    assert "Our App Will Only Be Available For 1 More Month!" in captured
    assert f"Wrote {out}" in captured


def test_main_missing_dir_returns_2(tmp_path: Path, capsys) -> None:
    assert script.main(["--dir", str(tmp_path / "nope")]) == 2
    assert "no such directory" in capsys.readouterr().err


def test_main_prompts_for_dir(monkeypatch, tmp_path: Path, capsys) -> None:
    sender_dir = _plant_sender_dir(tmp_path)
    monkeypatch.setattr("builtins.input", lambda _: str(sender_dir))
    assert script.main(["--output", str(tmp_path / "out.csv")]) == 0
    assert "3 .eml file(s) read" in capsys.readouterr().out


def test_main_prompt_eof_returns_2(monkeypatch, capsys) -> None:
    def _raise(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", _raise)
    assert script.main([]) == 2
    assert "a directory is required" in capsys.readouterr().err


def test_main_empty_dir_writes_header_only(tmp_path: Path, capsys) -> None:
    out = tmp_path / "out.csv"
    assert script.main(["--dir", str(tmp_path), "--output", str(out)]) == 0
    assert out.read_text(encoding="utf-8").splitlines() == [
        ",".join(script.CASHBACK_FIELDS)
    ]
    captured = capsys.readouterr().out
    assert "0 .eml file(s) read" in captured
    assert "0 row(s) written (0 receipt, 0 payment)" in captured
    assert "0 message(s) skipped/unparsed" in captured
