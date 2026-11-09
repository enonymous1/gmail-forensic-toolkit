"""Suggest a brands file from the senders in the search index.

The brand for a sender is normally resolved from a domain -> brand
mapping (a JSON file, or the five built-in defaults). Most archives
have far more sender domains than any hand-maintained file, so this
command gleams the mapping from the data itself: it counts messages
per sender domain in the index, derives a brand for each domain the
current mapping does not already cover, and writes the suggestions
as a JSON file for review. Edit the names you dislike, then use the
file with ``--brands`` on import, archive, organize, and index
commands. Read-only against the index.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer

from ..branding import (
    derive_brand_from_domain,
    is_infrastructure_domain,
    load_brands,
)
from ..index_db import default_db_path, sender_domain_counts
from ..paths import ensure_directory, write_text_atomic

app = typer.Typer(help="Suggest a brands file from the senders in the search index.")


def suggest_brands(
    exports_dir: Path,
    output: Path,
    brands_path: Path | None = None,
) -> dict[str, Any]:
    """Write suggested domain -> brand mappings to *output*.

    Domains come from the search index's senders, counted by
    messages. A domain already covered by the brands file (directly
    or as a subdomain of a mapped domain) is not suggested, and
    neither is a generic/free-mail domain or a sending-infrastructure
    domain (Mailchimp, SendGrid, and the rest): for those the brand
    comes from each sender's display name at resolve time, not from
    a domain mapping, so they do not belong in the file. Returns a
    summary with the top suggestions by message count.
    """
    brands = load_brands(brands_path)
    counts = sender_domain_counts(default_db_path(exports_dir))
    if not counts:
        raise typer.BadParameter("No usable index — run `index build` first.")
    suggestions: dict[str, str] = {}
    covered_messages = 0
    ranked: list[tuple[str, str, int]] = []
    for domain, count in counts:
        if domain in brands:
            continue
        if any(domain.endswith(f".{key}") for key in brands):
            continue
        if is_infrastructure_domain(domain):
            continue
        brand = derive_brand_from_domain(domain)
        if not brand:
            continue
        suggestions[domain] = brand
        covered_messages += count
        ranked.append((domain, brand, count))
    ensure_directory(output.parent)
    write_text_atomic(output, json.dumps(suggestions, indent=2, sort_keys=True))
    return {
        "domains": len(suggestions),
        "messages": covered_messages,
        "top": ranked[:10],
    }


@app.command()
def suggest(
    exports_dir: Path = typer.Option(
        Path("exports"),
        "--exports-dir",
        help="Root directory for exports.",
    ),
    output: Path = typer.Option(
        Path("brands.json"),
        "--output",
        help="Where to write the suggested mappings.",
    ),
    brands: Path | None = typer.Option(
        None,
        "--brands",
        help="Existing brands file; domains it covers are not suggested.",
    ),
) -> None:
    """Suggest a brands file from the senders in the search index."""
    result = suggest_brands(exports_dir, output, brands)
    typer.echo(
        f"{result['domains']} domain(s) suggested, "
        f"covering {result['messages']:,} message(s)."
    )
    for domain, brand, count in result["top"]:
        typer.echo(f"  {domain} -> {brand} ({count:,} messages)")
    typer.echo(
        f"\nSaved to {output} — review it, edit the names you dislike, "
        "and use it with --brands."
    )


if __name__ == "__main__":
    app()
