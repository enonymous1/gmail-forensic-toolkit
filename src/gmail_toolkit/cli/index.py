"""Build and query a SQLite search index over ``exports/``.

The index is a derived cache, not a store (see ``index_db``): rebuild
it any time with ``index build``, refresh it incrementally with
``index update`` after archiving or importing more reports. The
viewer reads it when it exists, so a build is what makes the viewer
fast on a large library.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import typer

from ..branding import load_brands
from ..index_db import (
    build_index,
    default_db_path,
    index_stats,
    search_index,
    update_index,
)
from .validators import positive_int_callback

app = typer.Typer(help="Build and query a SQLite search index over exports/.")


def _resolve_db(exports_dir: Path, db: Path | None) -> Path:
    return db if db is not None else default_db_path(exports_dir)


def _handle_db_error(exc: Exception) -> None:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=1)


def _make_index_progress(verb: str) -> Callable[[int, int], None]:
    """A progress reporter for ``index build`` / ``index update``.

    The first call (done == 0) prints the scale immediately, so a
    long run never sits silent; later calls print the count, the
    total, and a percentage. All of it goes to stderr, so stdout
    stays clean for the summary line.
    """

    def _report(done: int, total: int) -> None:
        if done == 0:
            typer.echo(f"{verb} {total:,} report(s)...", err=True)
        else:
            pct = done / total * 100 if total else 100
            typer.echo(f"  ... {done:,} / {total:,} ({pct:.0f}%)", err=True)

    return _report


@app.command()
def build(
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Index path (default: <exports-dir>/index.db)."
    ),
    quiet: bool = typer.Option(
        False, "--quiet", help="Suppress progress output (the summary still prints)."
    ),
    workers: int = typer.Option(
        1,
        "--workers",
        help="Processes to parse reports with (1 = sequential).",
    ),
    brands: Path | None = typer.Option(
        None,
        "--brands",
        help="Brands file (JSON domain -> brand); default: built-ins only.",
    ),
) -> None:
    """Full rebuild of the index from all of ``exports/``."""
    if workers < 1:
        raise typer.BadParameter("--workers needs at least 1")
    db_path = _resolve_db(exports_dir, db)
    try:
        counts = build_index(
            exports_dir,
            db_path,
            progress=None if quiet else _make_index_progress("Indexing"),
            workers=workers,
            brands=load_brands(brands),
        )
    except (FileNotFoundError, sqlite3.OperationalError) as exc:
        _handle_db_error(exc)
        return
    typer.echo(
        f"Indexed {counts['messages']} message(s), {counts['labels']} label(s),"
        f" {counts['events']} event(s) into {db_path}."
    )


@app.command()
def update(
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Index path (default: <exports-dir>/index.db)."
    ),
    quiet: bool = typer.Option(
        False, "--quiet", help="Suppress progress output (the summary still prints)."
    ),
    workers: int = typer.Option(
        1,
        "--workers",
        help="Processes to parse reports with (1 = sequential).",
    ),
    brands: Path | None = typer.Option(
        None,
        "--brands",
        help="Brands file (JSON domain -> brand); default: built-ins only.",
    ),
) -> None:
    """Incremental update: re-parse only new, changed, or gone reports.

    With no database yet this is a full build.
    """
    if workers < 1:
        raise typer.BadParameter("--workers needs at least 1")
    db_path = _resolve_db(exports_dir, db)
    try:
        counts = update_index(
            exports_dir,
            db_path,
            progress=None if quiet else _make_index_progress("Updating"),
            workers=workers,
            brands=load_brands(brands),
        )
    except (FileNotFoundError, sqlite3.OperationalError) as exc:
        _handle_db_error(exc)
        return
    typer.echo(
        f"Index updated: {counts['added']} added, {counts['updated']} updated,"
        f" {counts['removed']} removed ({counts['messages']} total),"
        f" {counts['labels']} label(s), {counts['events']} event(s),"
        f" {counts['brands']} brand(s) re-derived."
    )


@app.command()
def search(
    query: str = typer.Argument(
        "",
        help="Search terms, ANDed (matched against brand, sender, subject, body). "
        "May be omitted when an indicator filter is given.",
    ),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Index path (default: <exports-dir>/index.db)."
    ),
    brand: str | None = typer.Option(None, "--brand", help="Only this brand."),
    sender: str | None = typer.Option(None, "--sender", help="Sender substring match."),
    domain: str | None = typer.Option(
        None, "--domain", help="Only messages linking to this domain."
    ),
    ip: str | None = typer.Option(
        None, "--ip", help="Only messages carrying this IP address."
    ),
    url: str | None = typer.Option(
        None, "--url", help="Only messages linking to this exact URL."
    ),
    sha: str | None = typer.Option(
        None,
        "--hash",
        help="Only messages with an attachment of this SHA-256 (a prefix matches).",
    ),
    tag: str | None = typer.Option(
        None, "--tag", help="Only messages carrying this tag."
    ),
    participant: str | None = typer.Option(
        None,
        "--participant",
        help="Only messages involving this address (any role: from, to, cc).",
    ),
    label: str | None = typer.Option(
        None,
        "--label",
        help="Only messages carrying this Gmail label (exact label, case-insensitive).",
    ),
    limit: int = typer.Option(
        20,
        "--limit",
        callback=positive_int_callback,
        help="Maximum results.",
    ),
) -> None:
    """Full-text search over indexed reports, best matches first.

    With no search terms, the indicator, tag, participant, and label
    filters pivot on their own: every message linking to a domain,
    carrying an IP, holding an attachment hash, carrying a tag,
    involving a participant, or carrying a Gmail label, most recent
    first.
    """
    db_path = _resolve_db(exports_dir, db)
    try:
        results = search_index(
            db_path,
            query,
            brand=brand,
            sender=sender,
            domain=domain,
            ip=ip,
            url=url,
            sha=sha,
            tag=tag,
            participant=participant,
            label=label,
            limit=limit,
        )
    except (FileNotFoundError, sqlite3.OperationalError) as exc:
        _handle_db_error(exc)
        return
    if not results:
        typer.echo("No matches.")
        return
    for result in results:
        typer.echo(
            f"{result['date']} | {result['brand']} | {result['sender']} |"
            f" {result['subject']}"
        )
        typer.echo(f"  {result['report_path']}")
        if result.get("snippet"):
            typer.echo(f"  …{result['snippet']}…")


@app.command()
def stats(
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Index path (default: <exports-dir>/index.db)."
    ),
) -> None:
    """Totals and breakdowns from the index."""
    db_path = _resolve_db(exports_dir, db)
    try:
        data = index_stats(db_path)
    except (FileNotFoundError, sqlite3.OperationalError) as exc:
        _handle_db_error(exc)
        return
    typer.echo(
        f"Messages: {data['messages']} | Labels: {data['labels']}"
        f" | Events: {data['events']}"
    )
    for heading, rows in (
        ("By brand", data["by_brand"]),
        ("By type", data["by_type"]),
        ("By scope", data["by_scope"]),
        ("Top senders", data["top_senders"]),
        ("Top domains", data["top_domains"]),
        ("Top IPs", data["top_ips"]),
    ):
        typer.echo(f"{heading}:")
        if not rows:
            typer.echo("  (none)")
        for name, count in rows:
            typer.echo(f"  {name or '(blank)'}: {count}")
    typer.echo(
        f"Indicators: {data['unique_domains']} unique domain(s),"
        f" {data['unique_ips']} unique IP(s)"
    )
    typer.echo(
        f"Tracking: {data['tracking_pixels']} pixel(s),"
        f" {data['tracking_links']} link(s)"
    )
    start, end = data["date_span"]
    if start is None:
        typer.echo("Date span: unknown (no dated reports)")
    else:
        typer.echo(f"Date span: {start} to {end}")
