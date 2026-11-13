"""Tests for branding resolution and path helpers."""

from __future__ import annotations

from datetime import datetime

import pytest

from gmail_toolkit.branding import (
    CANONICAL_BRAND_NAMES,
    DEFAULT_BRANDS,
    canonical_brand_name,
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


# Canonical pins (2.59.0): the 33 duplicate pairs found live on
# 2026-11-13, as (sender domain, loser form, survivor). The bare
# domain derives the survivor through the map pin; the loser form as
# a display name from a sending-infrastructure domain derives it
# through the canonical table — both paths must land on the survivor,
# or the pair re-forms after a merge.
_PINNED_PAIRS = [
    ("homedepot.com", "Homedepot", "Home Depot"),
    ("pizzahut.com", "Pizzahut", "Pizza Hut"),
    ("papajohns.com", "Papajohns", "Papa Johns"),
    ("underarmour.com", "Underarmour", "Under Armour"),
    ("tropicalsmoothie.com", "Tropicalsmoothie", "Tropical Smoothie"),
    ("littlecaesars.com", "Littlecaesars", "Little Caesars"),
    ("longhornsteakhouse.com", "Longhornsteakhouse", "LongHorn Steakhouse"),
    ("khanacademy.org", "Khanacademy", "Khan Academy"),
    ("duke-energy.com", "Dukeenergy", "Duke-Energy"),
    ("dukeenergy.com", "Dukeenergy", "Duke-Energy"),
    ("fuelrewards.com", "Fuelrewards", "FUEL REWARDS"),
    ("marketforce.com", "Marketforce", "Market Force"),
    ("myprepaidcenter.com", "Myprepaidcenter", "My Prepaid Center"),
    ("pandaexpress.com", "Pandaexpress", "Panda Express"),
    ("patriotsoftware.com", "Patriotsoftware", "Patriot Software"),
    ("rubytuesday.com", "Rubytuesday", "Ruby Tuesday"),
    ("shoppersconfidential.com", "Shoppersconfidential", "Shoppers Confidential"),
    ("studentbeans.com", "Studentbeans", "Student Beans"),
    ("tcgcollector.com", "Tcgcollector", "TCG Collector"),
    ("teamviewer.com", "Teamviewer", "Team Viewer"),
    ("thecapitalgrille.com", "Thecapitalgrille", "The Capital Grille"),
    ("totalwar.com", "Totalwar", "Total War"),
    ("valottery.com", "Valottery", "VA Lottery"),
    ("veteransunited.com", "Veteransunited", "Veterans United"),
    ("dickssportinggoods.com", "Dickssportinggoods", "DICK'S Sporting Goods"),
    ("brainscape.com", "Brainscape", "Brainscape"),
    ("brain-scape.com", "Brain-Scape", "Brainscape"),
    ("harristeeteremail.com", "Harristeeteremail", "Harristeeter-Email"),
    ("harristeeter-email.com", "Harristeeter-Email", "Harristeeter-Email"),
    ("adamevestores.com", "Adameve", "Adam&Eve"),
    ("adamandeve.com", "Adameve", "Adam&Eve"),
    ("ipsos-mysteryshopping.com", "Ipsosmysteryshopping", "Ipsos-Mysteryshopping"),
    ("gig-work.com", "GigWork", "Gig-Work"),
    ("wendys.com", "Wendys", "Wendy's"),
]


@pytest.mark.parametrize("domain,loser,survivor", _PINNED_PAIRS)
def test_pinned_pair_both_forms_derive_survivor(domain, loser, survivor):
    # Bare domain: the map pin wins over the title-cased derivation.
    assert resolve_brand(f"sender@{domain}") == survivor
    # The loser as a display name from a sending-infrastructure
    # domain: the name is used as written, then canonicalized.
    assert resolve_brand_from_map(f"{loser} <sender@mailchimpapp.com>", {}) == survivor
    # The survivor itself is stable.
    assert resolve_brand(f"{survivor} <sender@{domain}>") == survivor
    assert canonical_brand_name(loser) == survivor


def test_canonical_table_covers_derived_variants():
    # Adamandeve / Adamevestores are the title-cased derivations of
    # the Adam & Eve sender domains, and they normalize differently
    # from the pair key (adamandeve / adamevestores vs adameve) — a
    # sender using either spelling as a display name would otherwise
    # file under a third label.
    assert canonical_brand_name("Adamandeve") == "Adam&Eve"
    assert canonical_brand_name("Adamevestores") == "Adam&Eve"


def test_pinned_pairs_cover_every_canonical_entry():
    # Every canonical entry has at least one pinned domain proving
    # the bare-domain form derives the survivor.
    pinned_survivors = {survivor for _, _, survivor in _PINNED_PAIRS}
    assert set(CANONICAL_BRAND_NAMES.values()) - pinned_survivors == {
        # Marker pairs: derivation never produces `/`, `~` or `$`,
        # so no domain can pin them; the merge's survivor record is
        # the table entry itself.
        "Billing/AT&T",
        "INBOX/By Sender/Microsoft/Microsoft Store",
        "Rewards/Miles Rewards",
    }


def test_canonical_table_governs_a_squashed_brands_file():
    # A brands file generated by `brands suggest` maps the domain to
    # the squashed derivation (``Homedepot``) — the canonical table
    # still returns the survivor, so the file cannot re-split a
    # merged pair. The file still decides *which* brand a domain
    # belongs to; the table only fixes the spelling.
    brands = {"homedepot.com": "Homedepot", "example.com": "Example"}
    assert resolve_brand_from_map("sender@homedepot.com", brands) == "Home Depot"
    assert resolve_brand_from_map("sender@example.com", brands) == "Example"


def test_default_brands_pin_known_domains():
    assert DEFAULT_BRANDS["homedepot.com"] == "Home Depot"
    assert DEFAULT_BRANDS["ipsos-mysteryshopping.com"] == "Ipsos-Mysteryshopping"
    # ipsos.com is a different brand (Ipsos, the parent company), not
    # the mystery-shopping one — it must not be pinned to the pair.
    assert "ipsos.com" not in DEFAULT_BRANDS
