"""Tests for brand derivation, the index-time brand, and `brands suggest`."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from typer.testing import CliRunner

from gmail_toolkit import index_db
from gmail_toolkit.cli.main import app
from tests.test_index import _make_report

runner = CliRunner()


def _report(root: Path, brand_dir: str, filename: str, **kwargs) -> None:
    sender_dir = root / brand_dir
    sender_dir.mkdir(parents=True, exist_ok=True)
    (sender_dir / filename).write_text(_make_report(**kwargs), encoding="utf-8")


def _brand_by_subject(db_path: Path) -> dict[str, str]:
    connection = sqlite3.connect(db_path)
    try:
        return {
            row[0]: row[1]
            for row in connection.execute("SELECT subject, brand FROM messages")
        }
    finally:
        connection.close()


def _brand_fixture(tmp_path: Path) -> Path:
    root = tmp_path / "exports"
    _report(
        root,
        "Individual/slickdeals_at_da_slickdeals_net",
        "2026-07-21_1000_Slickdeals.md",
        sender="Slickdeals Alerts <deals@da.slickdeals.net>",
        subject="Slickdeals",
        date=datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
        brand="Individual",
        message_id="brand-1",
    )
    _report(
        root,
        "Individual/someone_at_gmail_com",
        "2026-07-21_1001_Personal.md",
        sender="A Person <someone@gmail.com>",
        subject="Personal",
        date=datetime(2026, 7, 21, 10, 1, tzinfo=timezone.utc),
        brand="Individual",
        message_id="brand-2",
    )
    _report(
        root,
        "Example/slickdeals_at_da_slickdeals_net",
        "2026-07-21_1002_Explicit.md",
        sender="Slickdeals Alerts <deals@da.slickdeals.net>",
        subject="Explicit",
        date=datetime(2026, 7, 21, 10, 2, tzinfo=timezone.utc),
        brand="Example",
        message_id="brand-3",
    )
    return root


def test_index_build_derives_brand_for_individual_reports(tmp_path: Path) -> None:
    root = _brand_fixture(tmp_path)
    index_db.build_index(root)
    by_subject = _brand_by_subject(root / "index.db")
    # The frontmatter fallback is replaced by the derived brand.
    assert by_subject["Slickdeals"] == "Slickdeals"
    # A generic domain stays Individual.
    assert by_subject["Personal"] == "Individual"


def test_index_build_keeps_an_explicit_brand(tmp_path: Path) -> None:
    root = _brand_fixture(tmp_path)
    index_db.build_index(root)
    # The explicit frontmatter brand wins over the derivation.
    assert _brand_by_subject(root / "index.db")["Explicit"] == "Example"


def test_index_update_rederives_brand_for_individual_rows(tmp_path: Path) -> None:
    root = _brand_fixture(tmp_path)
    index_db.build_index(root)
    # Simulate an index built before derivation existed: the
    # Slickdeals row is stored as Individual, as its frontmatter says.
    connection = sqlite3.connect(root / "index.db")
    connection.execute(
        "UPDATE messages SET brand = 'Individual' WHERE subject = 'Slickdeals'"
    )
    connection.commit()
    connection.close()
    # No report changed, so the manifest re-parses nothing — the
    # re-derivation pass is what restores the brand.
    counts = index_db.update_index(root)
    assert counts["brands"] == 1
    by_subject = _brand_by_subject(root / "index.db")
    assert by_subject["Slickdeals"] == "Slickdeals"
    # A generic domain stays Individual, and an explicit brand is untouched.
    assert by_subject["Personal"] == "Individual"
    assert by_subject["Explicit"] == "Example"


def test_index_update_rederives_brand_from_explicit_map(tmp_path: Path) -> None:
    root = _brand_fixture(tmp_path)
    index_db.build_index(root)
    assert _brand_by_subject(root / "index.db")["Personal"] == "Individual"
    # An explicit mapping wins over the generic-domain fallback.
    counts = index_db.update_index(root, brands={"gmail.com": "Personal"})
    assert counts["brands"] == 1
    assert _brand_by_subject(root / "index.db")["Personal"] == "Personal"


def test_index_update_derives_brand_too(tmp_path: Path) -> None:
    root = _brand_fixture(tmp_path)
    index_db.build_index(root)
    # A new report, added after the build, gets the derived brand on update.
    _report(
        root,
        "Individual/vettixer_at_vettixer_org",
        "2026-07-21_1003_VetTix.md",
        sender="Veteran Tickets Foundation <noreply@vettixer.org>",
        subject="VetTix",
        date=datetime(2026, 7, 21, 10, 3, tzinfo=timezone.utc),
        brand="Individual",
        message_id="brand-4",
    )
    index_db.update_index(root)
    by_subject = _brand_by_subject(root / "index.db")
    assert by_subject["VetTix"] == "Vettixer"


def test_index_build_derives_brand_from_sender_name_for_infrastructure(
    tmp_path: Path,
) -> None:
    root = tmp_path / "exports"
    _report(
        root,
        "Individual/acme_at_m-sender-sib_com",
        "2026-07-21_1000_Acme.md",
        sender="Acme Corp <bounce@12345.m-sender-sib.com>",
        subject="Acme",
        date=datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
        brand="Individual",
        message_id="brand-esp-1",
    )
    index_db.build_index(root)
    assert _brand_by_subject(root / "index.db")["Acme"] == "Acme Corp"


def test_brands_suggest_skips_infrastructure_domains(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    _report(
        root,
        "Individual/acme_at_m-sender-sib_com",
        "2026-07-21_1000_Acme.md",
        sender="Acme Corp <bounce@12345.m-sender-sib.com>",
        subject="Acme",
        date=datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc),
        brand="Individual",
        message_id="brand-esp-1",
    )
    _report(
        root,
        "Individual/slickdeals_at_da_slickdeals_net",
        "2026-07-21_1001_Slickdeals.md",
        sender="Slickdeals Alerts <deals@da.slickdeals.net>",
        subject="Slickdeals",
        date=datetime(2026, 7, 21, 10, 1, tzinfo=timezone.utc),
        brand="Individual",
        message_id="brand-esp-2",
    )
    index_db.build_index(root)
    output = tmp_path / "brands.json"
    result = runner.invoke(
        app,
        [
            "brands",
            "suggest",
            "--exports-dir",
            str(root),
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(output.read_text(encoding="utf-8"))
    # The infrastructure domain has no single brand (it varies by
    # sender), so it is not suggested; the ordinary domain is.
    assert data == {"da.slickdeals.net": "Slickdeals"}


def test_brands_suggest_writes_mappings(tmp_path: Path) -> None:
    root = _brand_fixture(tmp_path)
    index_db.build_index(root)
    output = tmp_path / "brands.json"
    result = runner.invoke(
        app,
        [
            "brands",
            "suggest",
            "--exports-dir",
            str(root),
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(output.read_text(encoding="utf-8"))
    # Slickdeals is suggested (derived); Gmail is not (generic).
    assert data == {"da.slickdeals.net": "Slickdeals"}
    assert "1 domain(s) suggested" in result.output
    assert "Slickdeals" in result.output


def test_brands_suggest_skips_domains_in_the_brands_file(tmp_path: Path) -> None:
    root = _brand_fixture(tmp_path)
    index_db.build_index(root)
    brands_file = tmp_path / "mine.json"
    brands_file.write_text(
        json.dumps({"da.slickdeals.net": "Slickdeals Deals"}), encoding="utf-8"
    )
    output = tmp_path / "brands.json"
    result = runner.invoke(
        app,
        [
            "brands",
            "suggest",
            "--exports-dir",
            str(root),
            "--output",
            str(output),
            "--brands",
            str(brands_file),
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text(encoding="utf-8")) == {}
    assert "0 domain(s) suggested" in result.output


def test_brands_suggest_refuses_missing_index(tmp_path: Path) -> None:
    root = tmp_path / "exports"
    root.mkdir()
    result = runner.invoke(
        app,
        ["brands", "suggest", "--exports-dir", str(root)],
    )
    assert result.exit_code != 0
    assert "No usable index" in result.output
