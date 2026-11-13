"""Brand resolution from a sender's domain."""

from __future__ import annotations

import json
from email.utils import parseaddr
from pathlib import Path

from .gmail_api import _normalize_label_name

DEFAULT_BRANDS: dict[str, str] = {
    "google.com": "Google",
    "microsoft.com": "Microsoft",
    "github.com": "GitHub",
    "apple.com": "Apple",
    "amazon.com": "Amazon",
    # Canonical pins (2.59.0): each domain below once derived the
    # squashed form of a brand that also exists live under its
    # as-written name (``homedepot.com`` -> ``Homedepot`` alongside
    # ``Home Depot``), so the two labels split one brand's mail. The
    # pin makes both the bare-domain and the display-name form
    # resolve to the survivor, and `brands suggest` skips the domain
    # instead of re-suggesting the squashed name. The canonical
    # spellings themselves live in CANONICAL_BRAND_NAMES, which also
    # covers senders the map cannot reach (a display name in the
    # loser form, a brands file that still maps the domain to the
    # squashed form).
    "homedepot.com": "Home Depot",
    "pizzahut.com": "Pizza Hut",
    "papajohns.com": "Papa Johns",
    "underarmour.com": "Under Armour",
    "tropicalsmoothie.com": "Tropical Smoothie",
    "littlecaesars.com": "Little Caesars",
    "longhornsteakhouse.com": "LongHorn Steakhouse",
    "khanacademy.org": "Khan Academy",
    "duke-energy.com": "Duke-Energy",
    "dukeenergy.com": "Duke-Energy",
    "fuelrewards.com": "FUEL REWARDS",
    "marketforce.com": "Market Force",
    "myprepaidcenter.com": "My Prepaid Center",
    "pandaexpress.com": "Panda Express",
    "patriotsoftware.com": "Patriot Software",
    "rubytuesday.com": "Ruby Tuesday",
    "shoppersconfidential.com": "Shoppers Confidential",
    "studentbeans.com": "Student Beans",
    "tcgcollector.com": "TCG Collector",
    "teamviewer.com": "Team Viewer",
    "thecapitalgrille.com": "The Capital Grille",
    "totalwar.com": "Total War",
    "valottery.com": "VA Lottery",
    "veteransunited.com": "Veterans United",
    "dickssportinggoods.com": "DICK'S Sporting Goods",
    "brainscape.com": "Brainscape",
    "brain-scape.com": "Brainscape",
    "harristeeteremail.com": "Harristeeter-Email",
    "harristeeter-email.com": "Harristeeter-Email",
    "adamevestores.com": "Adam&Eve",
    "adamandeve.com": "Adam&Eve",
    "ipsos-mysteryshopping.com": "Ipsos-Mysteryshopping",
    "gig-work.com": "Gig-Work",
    "wendys.com": "Wendy's",
}

# Canonical spelling of a brand, keyed by the normalized brand name
# (the same key Gmail compares label names by: casefolded,
# separators stripped — see gmail_api._normalize_label_name). One
# entry per duplicate pair found live on 2026-11-13 (33 pairs in the
# joined label details): both spellings of the pair normalize to
# this key, so whichever form a sender derives resolves to the
# survivor, and `labels merge` uses the same table to pick the
# survivor — one source of truth, so a merge cannot re-form on the
# next relabel or archive run. The survivor is the as-written form
# (the cleanup's own canonical label where it had one: the
# brand-label-review keep list), and for marker pairs the plain form
# without markers. Three entries can never be reached by derivation
# (``Billing/AT&T`` and the two ``/``-path pairs — derivation never
# produces ``/``, ``~`` or ``$``), but they are the merge's survivor
# record for those pairs, so they stay in the table. The GigWork
# pair has no live survivor (both labels are empty and the merge
# deletes both); its entry pins future filings to the domain-derived
# form so the pair cannot re-form either. Two further entries are
# derived-brand aliases, not pairs: ``Adamandeve`` and
# ``Adamevestores`` are the title-cased derivations of the Adam & Eve
# sender domains, and they normalize differently from the pair key
# (``adamandeve`` / ``adamevestores`` vs ``adameve``), so without
# them a sender using either spelling as a display name would file
# under a third label.
CANONICAL_BRAND_NAMES: dict[str, str] = {
    "adameve": "Adam&Eve",
    "adamandeve": "Adam&Eve",
    "adamevestores": "Adam&Eve",
    "billingatt": "Billing/AT&T",
    "brainscape": "Brainscape",
    "dickssportinggoods": "DICK'S Sporting Goods",
    "dukeenergy": "Duke-Energy",
    "fuelrewards": "FUEL REWARDS",
    "gigwork": "Gig-Work",
    "harristeeteremail": "Harristeeter-Email",
    "homedepot": "Home Depot",
    "inboxbysendermicrosoftmicrosoftstore": (
        "INBOX/By Sender/Microsoft/Microsoft Store"
    ),
    "ipsosmysteryshopping": "Ipsos-Mysteryshopping",
    "khanacademy": "Khan Academy",
    "littlecaesars": "Little Caesars",
    "longhornsteakhouse": "LongHorn Steakhouse",
    "marketforce": "Market Force",
    "myprepaidcenter": "My Prepaid Center",
    "pandaexpress": "Panda Express",
    "papajohns": "Papa Johns",
    "patriotsoftware": "Patriot Software",
    "pizzahut": "Pizza Hut",
    "rewardsmilesrewards": "Rewards/Miles Rewards",
    "rubytuesday": "Ruby Tuesday",
    "shoppersconfidential": "Shoppers Confidential",
    "studentbeans": "Student Beans",
    "tcgcollector": "TCG Collector",
    "teamviewer": "Team Viewer",
    "thecapitalgrille": "The Capital Grille",
    "totalwar": "Total War",
    "tropicalsmoothie": "Tropical Smoothie",
    "underarmour": "Under Armour",
    "valottery": "VA Lottery",
    "veteransunited": "Veterans United",
    "wendys": "Wendy's",
}


def canonical_brand_name(brand: str) -> str:
    """The canonical spelling of *brand*, or *brand* unchanged.

    A brand whose normalized form is a known duplicate pair
    (CANONICAL_BRAND_NAMES) comes back as the survivor, so the
    squashed derivation and the as-written name file under one
    label. Anything else passes through untouched.
    """
    return CANONICAL_BRAND_NAMES.get(_normalize_label_name(brand), brand)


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

# Sending infrastructure: email-service-provider and mail-transfer
# domains that carry other companies' mail, so the domain is the
# sending service, not the sender. For these, the brand is derived
# from the sender's display name instead (see
# derive_brand_from_sender_name). A domain in the brands file still
# wins over the name, so an explicit mapping can keep the service
# name when that is what the user wants.
INFRASTRUCTURE_DOMAINS: frozenset[str] = frozenset(
    {
        # Brevo / Sendinblue
        "m-sender-sib.com",
        "sendinblue.com",
        "brevo.com",
        # Mailchimp (including transactional Mandrill)
        "mailchimpapp.com",
        "list-manage.com",
        "campaign-archive.com",
        "mandrillapp.com",
        # SendGrid, Amazon SES, SparkPost, Mailgun, Postmark, Mailjet
        "sendgrid.net",
        "sendgrid.com",
        "amazonses.com",
        "sparkpostmail.com",
        "sparkpost.com",
        "mailgun.org",
        "mailgun.com",
        "postmarkapp.com",
        "mailjet.com",
        # Intercom, Facebook MTA, Responsys, OkNotify, ACS, Pxsmail
        "intercom-mail.com",
        "fbmta.com",
        "rsys2.com",
        "oknotify2.com",
        "acsemails.com",
        "pxsmail.com",
        "visiboak.net",
        # Other large senders
        "constantcontact.com",
        "ctct.net",
        "hubspotemail.net",
        "exacttarget.com",
        "marketo.com",
        "mktomail.com",
        "braze.com",
        "iterable.com",
        "klaviyo.com",
        "sendpulse.com",
        "omnisend.com",
        "convertkit.com",
        "activecampaign.com",
        "getresponse.com",
        "aweber.com",
        "mailerlite.com",
        "campaignmonitor.com",
        "createsend.com",
        "socketlabs.com",
        "smtp.com",
        "emarsys.net",
    }
)

# Display names that are not a brand: a role, a no-reply address, or
# a generic label. For these the domain derivation is the better
# signal, so the name is not used.
_GENERIC_SENDER_NAMES: frozenset[str] = frozenset(
    {
        "noreply",
        "no-reply",
        "no reply",
        "donotreply",
        "do-not-reply",
        "do not reply",
        "support",
        "customer service",
        "customerservice",
        "notifications",
        "notification",
        "alerts",
        "alert",
        "info",
        "admin",
        "service",
        "team",
        "hello",
        "contact",
        "mail",
        "newsletter",
        "newsletters",
        "updates",
        "update",
        "news",
        "automated",
        "system",
    }
)


def is_infrastructure_domain(domain: str) -> bool:
    """True when *domain* is (or is a subdomain of) a sending service."""
    domain = (domain or "").strip().lower()
    if not domain:
        return False
    if domain in INFRASTRUCTURE_DOMAINS:
        return True
    return any(domain.endswith(f".{key}") for key in INFRASTRUCTURE_DOMAINS)


def derive_brand_from_sender_name(email_address: str) -> str:
    """Derive a brand from the sender's display name, or "" when it cannot be one.

    The display name as written (``Acme Corp``), stripped of
    surrounding quotes and whitespace. Returns "" when there is no
    display name, when it is a bare address, or when it is a generic
    role/no-reply label — in those cases the domain derivation is the
    better signal. The name is used as written, not title-cased:
    display names are usually already in proper case, and
    title-casing would mangle names like ``McDonald's``.
    """
    name, _address = parseaddr(email_address)
    name = (name or "").strip().strip('"').strip()
    if not name:
        return ""
    if "@" in name:
        return ""
    if name.lower() in _GENERIC_SENDER_NAMES:
        return ""
    return name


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
    for a sending-infrastructure domain (Mailchimp, SendGrid, and the
    rest in :data:`INFRASTRUCTURE_DOMAINS`), the brand is derived
    from the sender's display name instead, since the domain is the
    sending service, not the sender. Generic/free-mail domains and
    addresses without a usable domain fall back to ``Individual``.

    The resolved name is then canonicalized
    (:func:`canonical_brand_name`): a mapping decides *which* brand a
    sender belongs to, the canonical table decides *how that brand is
    spelled*, so a brands file that still maps a domain to the
    squashed form (a file generated by ``brands suggest`` derives
    ``Homedepot``, not ``Home Depot``) cannot re-split a merged pair.
    """
    domain = extract_domain(email_address)
    if not domain:
        return "Individual"
    if domain in brands:
        return canonical_brand_name(brands[domain])
    for key, value in brands.items():
        if domain.endswith(f".{key}"):
            return canonical_brand_name(value)
    if is_infrastructure_domain(domain):
        name_brand = derive_brand_from_sender_name(email_address)
        if name_brand:
            return canonical_brand_name(name_brand)
    return canonical_brand_name(derive_brand_from_domain(domain) or "Individual")


def resolve_brand(
    email_address: str, brands_config_path: str | Path | None = None
) -> str:
    """Resolve a brand name from an email address using the brands config.

    Defaults to ``'Individual'`` when no brand is found. When
    *brands_config_path* is ``None`` or the file is missing, the built-in
    defaults in :data:`DEFAULT_BRANDS` are used.
    """
    return resolve_brand_from_map(email_address, load_brands(brands_config_path))
