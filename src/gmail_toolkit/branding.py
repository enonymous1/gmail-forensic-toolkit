"""Brand resolution from a sender's domain."""

from __future__ import annotations

import json
from email.utils import parseaddr
from pathlib import Path

DEFAULT_BRANDS: dict[str, str] = {
    "google.com": "Google",
    "microsoft.com": "Microsoft",
    "github.com": "GitHub",
    "apple.com": "Apple",
    "amazon.com": "Amazon",
}

# Free-mail / ISP / generic providers: a personal correspondent's
# brand is the person, not their mail provider, so these never
# derive a brand.
GENERIC_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "ymail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "aol.com",
        "protonmail.com",
        "proton.me",
        "pm.me",
        "yandex.com",
        "mail.com",
        "gmx.com",
        "zoho.com",
        "fastmail.com",
        "tutanota.com",
        "tuta.io",
        "hushmail.com",
        "inbox.com",
        "mail.ru",
        "qq.com",
        "163.com",
        "126.com",
        "sina.com",
        "sohu.com",
        "yeah.net",
    }
)

# Second-level parts under which the registrable domain is three
# labels (example.co.uk, example.com.au) rather than two.
_SECOND_LEVEL_SUFFIXES = frozenset({"co", "com", "org", "net", "edu", "gov", "ac"})


def registrable_domain(domain: str) -> str:
    """The registrable part of *domain* (subdomains stripped)."""
    labels = domain.lower().split(".")
    if len(labels) <= 2:
        return domain.lower()
    if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def derive_brand_from_domain(domain: str) -> str:
    """Derive a brand name from *domain*, or "" when it cannot be one.

    The registrable domain's first label, title-cased
    (``slickdeals.net`` -> ``Slickdeals``,
    ``em.target.com`` -> ``Target``). Generic/free-mail domains
    return "" — a personal correspondent's brand is the person, not
    their mail provider.
    """
    domain = (domain or "").strip().lower()
    if not domain or domain in GENERIC_DOMAINS:
        return ""
    first = registrable_domain(domain).split(".", 1)[0]
    if not first or first in _SECOND_LEVEL_SUFFIXES:
        return ""
    return first.title()


def load_brands(brands_config_path: str | Path | None) -> dict[str, str]:
    """Load domain -> brand mappings.

    Returns the built-in defaults when no path is given or the file does not
    exist, so the CLI works from an installed package without a config file
    in the current directory. A file that exists but is not a JSON object of
    strings raises :class:`ValueError` instead of silently falling back.
    """
    if brands_config_path is None:
        return dict(DEFAULT_BRANDS)
    path = Path(brands_config_path)
    if not path.exists():
        return dict(DEFAULT_BRANDS)
    try:
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Brands file is not valid JSON: {path}: {exc}") from exc
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in data.items()
    ):
        raise ValueError(f"Brands file must be a JSON object of strings: {path}")
    return {key.lower(): value for key, value in data.items()}


def extract_domain(email_address: str) -> str:
    """Extract the lower-cased domain from a bare address or ``Name <addr>``."""
    _name, address = parseaddr(email_address)
    candidate = address or email_address.strip()
    if "@" not in candidate:
        return ""
    return candidate.rsplit("@", 1)[-1].strip().strip(">").lower()


def resolve_brand_from_map(email_address: str, brands: dict[str, str]) -> str:
    """Resolve a brand from *brands*, matching subdomains to parent domains.

    An explicit mapping wins. Otherwise the brand is derived from the
    sender's registrable domain (``slickdeals.net`` -> ``Slickdeals``);
    generic/free-mail domains and addresses without a usable domain
    fall back to ``Individual``.
    """
    domain = extract_domain(email_address)
    if not domain:
        return "Individual"
    if domain in brands:
        return brands[domain]
    for key, value in brands.items():
        if domain.endswith(f".{key}"):
            return value
    return derive_brand_from_domain(domain) or "Individual"


def resolve_brand(
    email_address: str, brands_config_path: str | Path | None = None
) -> str:
    """Resolve a brand name from an email address using the brands config.

    Defaults to ``'Individual'`` when no brand is found. When
    *brands_config_path* is ``None`` or the file is missing, the built-in
    defaults in :data:`DEFAULT_BRANDS` are used.
    """
    return resolve_brand_from_map(email_address, load_brands(brands_config_path))
