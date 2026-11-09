"""Tests for branding resolution and path helpers."""

from __future__ import annotations

from datetime import datetime

import pytest

from gmail_toolkit.branding import (
    derive_brand_from_domain,
    derive_brand_from_sender_name,
    extract_domain,
    is_infrastructure_domain,
    load_brands,
    registrable_domain,
    resolve_brand,
    resolve_brand_from_map,
)
from gmail_toolkit.paths import (
    get_base_filename,
    next_available_path,
    sanitize_filename,
)


def test_extract_domain_handles_display_names_and_case():
    assert extract_domain("Fictional <Sender@Example.COM>") == "example.com"
    assert extract_domain("sender@example.com") == "example.com"
    assert extract_domain("not-an-address") == ""


def test_resolve_brand_subdomain_and_default():
    brands = {"example.com": "Example"}
    assert resolve_brand_from_map("a@mail.example.com", brands) == "Example"
    # No mapping: the brand is derived from the registrable domain.
    assert resolve_brand("a@mail.example.com", None) == "Example"
    assert resolve_brand("a@example.com") == "Example"
    assert resolve_brand("a@google.com") == "Google"
    assert resolve_brand("a@mail.google.com") == "Google"
    # Generic domains and bare names still fall back to Individual.
    assert resolve_brand("a@gmail.com") == "Individual"
    assert resolve_brand("not-an-address") == "Individual"


def test_derive_brand_from_domain():
    assert derive_brand_from_domain("slickdeals.net") == "Slickdeals"
    assert derive_brand_from_domain("da.slickdeals.net") == "Slickdeals"
    assert derive_brand_from_domain("em.target.com") == "Target"
    assert derive_brand_from_domain("rs.email.nextdoor.com") == "Nextdoor"
    assert derive_brand_from_domain("example.co.uk") == "Example"
    assert derive_brand_from_domain("mail.example.com.au") == "Example"
    assert derive_brand_from_domain("gmail.com") == ""
    assert derive_brand_from_domain("yahoo.com") == ""
    assert derive_brand_from_domain("") == ""
    assert derive_brand_from_domain("not-a-domain") == "Not-A-Domain"


def test_registrable_domain():
    assert registrable_domain("example.com") == "example.com"
    assert registrable_domain("mail.example.com") == "example.com"
    assert registrable_domain("example.co.uk") == "example.co.uk"
    assert registrable_domain("mail.example.co.uk") == "example.co.uk"
    assert registrable_domain("example.com.au") == "example.com.au"


def test_derive_brand_from_sender_name():
    assert (
        derive_brand_from_sender_name("Acme Corp <bounce@12345.m-sender-sib.com>")
        == "Acme Corp"
    )
    # The name is used as written, not title-cased.
    assert (
        derive_brand_from_sender_name("McDonald's <a@mailchimpapp.com>") == "McDonald's"
    )
    assert derive_brand_from_sender_name("sender@example.com") == ""
    assert derive_brand_from_sender_name("noreply <a@mailchimpapp.com>") == ""
    assert derive_brand_from_sender_name("Do Not Reply <a@mailchimpapp.com>") == ""
    assert derive_brand_from_sender_name("Support <a@mailchimpapp.com>") == ""
    assert derive_brand_from_sender_name("") == ""


def test_is_infrastructure_domain():
    assert is_infrastructure_domain("mailchimpapp.com")
    assert is_infrastructure_domain("12345.m-sender-sib.com")
    assert is_infrastructure_domain("rsys2.com")
    assert not is_infrastructure_domain("slickdeals.net")
    assert not is_infrastructure_domain("patreon.com")
    assert not is_infrastructure_domain("")


def test_resolve_brand_infrastructure_uses_sender_name():
    # The sending service is not the brand; the sender's name is.
    assert (
        resolve_brand_from_map("Acme Corp <bounce@12345.m-sender-sib.com>", {})
        == "Acme Corp"
    )
    assert (
        resolve_brand_from_map("Little Caesars <a@potbelly.fbmta.com>", {})
        == "Little Caesars"
    )
    # No usable name: fall back to the domain derivation.
    assert resolve_brand_from_map("noreply <a@mailchimpapp.com>", {}) == "Mailchimpapp"
    assert resolve_brand_from_map("a@mailchimpapp.com", {}) == "Mailchimpapp"
    # An explicit mapping still wins over the name.
    brands = {"m-sender-sib.com": "Brevo"}
    assert (
        resolve_brand_from_map("Acme Corp <bounce@12345.m-sender-sib.com>", brands)
        == "Brevo"
    )


def test_resolve_brand_explicit_map_wins_over_derivation():
    # An explicit mapping beats the derived name, even when they differ.
    brands = {"slickdeals.net": "Slickdeals Deals"}
    assert resolve_brand_from_map("a@da.slickdeals.net", brands) == "Slickdeals Deals"
    assert resolve_brand_from_map("a@slickdeals.net", brands) == "Slickdeals Deals"


def test_load_brands_missing_file_uses_defaults_and_invalid_raises(tmp_path):
    assert load_brands(tmp_path / "missing.json")["google.com"] == "Google"
    assert load_brands(None)["github.com"] == "GitHub"
    bad = tmp_path / "brands.json"
    bad.write_text('["not", "an", "object"]', encoding="utf-8")
    with pytest.raises(ValueError):
        load_brands(bad)
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        load_brands(malformed)


def test_sanitize_filename_and_base_filename():
    assert sanitize_filename('a/b:c"d*e?f<g>h|i') == "abcdefghi"
    assert sanitize_filename("  name.  ") == "name"
    assert sanitize_filename("///") == "untitled"
    stem = get_base_filename(datetime(2026, 7, 21, 10, 0), "Hello: World")
    assert stem == "2026-07-21_1000_Hello World"


def test_next_available_path_avoids_overwriting(tmp_path):
    first = tmp_path / "report.md"
    first.write_text("one", encoding="utf-8")
    second = next_available_path(first)
    assert second.name == "report_2.md"
    assert next_available_path(tmp_path / "free.md").name == "free.md"
