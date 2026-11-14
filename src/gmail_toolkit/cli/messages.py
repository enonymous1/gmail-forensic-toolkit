"""Move messages between labels (the messages module).

The labels module deals with labels only. This one moves the
messages: re-filing the messages that lost their brand filing when
the per-sender labels were deleted, one sender at a time.
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import typer

from ..auth import get_gmail_service
from ..deals_extract import (
    DEFAULT_SENDERS,
    deals_output_paths,
    extract_deals_from_exports,
    extract_summary,
    parser_for_sender,
    write_deals_csv,
    write_deals_json,
)
from ..messages_relabel import (
    apply_relabel_plan,
    build_relabel_plan,
    plan_summary,
    write_plan_csv,
)
from ..paths import resolve_derived_dir
from .validators import positive_int_callback

logger = logging.getLogger(__name__)

app = typer.Typer(help="Move messages between labels.")


def _parse_remove_labels(value: str | None) -> tuple[str, ...]:
    """Comma-separated label names to a tuple (empty when omitted)."""
    if value is None:
        return ()
    return tuple(name.strip() for name in value.split(",") if name.strip())


def _validate_archive_since(value: str | None) -> str | None:
    """An --archive-since date must parse as YYYY-MM-DD."""
    if value is None:
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        raise typer.BadParameter(
            f"--archive-since must be a date like 2026-11-09, not {value!r}"
        ) from None
    return value


@app.command()
def relabel(
    review_dir: Path = typer.Option(
        Path("brand-label-review"),
        "--review-dir",
        help="Folder holding labels-to-remove.csv and labels-to-create.csv.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the plan without making any API call.",
    ),
    plan_output: Path | None = typer.Option(
        None,
        "--plan-output",
        help=(
            "Write the full plan to this CSV (one row per sender: "
            "sender, brand, message count, estimated calls) so the "
            "changes can be reviewed before an apply. Written in a "
            "dry run and before a live apply."
        ),
    ),
    sender: str | None = typer.Option(
        None,
        "--sender",
        help=(
            "Only re-file one sender address (the first live run "
            "wants one sender, not all 1,896)."
        ),
    ),
    limit: int | None = typer.Option(
        None,
        "--limit",
        callback=positive_int_callback,
        help="Maximum senders to process, in plan order.",
    ),
    remove_labels: str | None = typer.Option(
        None,
        "--remove-labels",
        help=(
            "Comma-separated label names to strip from every message "
            "labelled, in the same call (INBOX takes a message out of "
            "the inbox). Nothing is removed by default — the run only "
            "adds the brand label."
        ),
    ),
    archive_check: bool = typer.Option(
        True,
        "--archive-check/--no-archive-check",
        help=(
            "Check recent messages per sender against the local "
            "archive and write the missing ones (see --archive-since). "
            "On by default."
        ),
    ),
    archive_since: str | None = typer.Option(
        None,
        "--archive-since",
        help=(
            "Cutoff date (YYYY-MM-DD) for the archive check: only "
            "messages after it are checked. Defaults to the newest "
            "message in the local index; without an index and without "
            "this flag the archive check is skipped."
        ),
    ),
    save_eml: bool = typer.Option(
        True,
        "--save-eml/--no-save-eml",
        help=(
            "Save the .eml beside each report the archive check "
            "writes, so the local archive stays previewable. On by "
            "default for this command."
        ),
    ),
    brands_path: Path | None = typer.Option(
        None, "--brands", help="Brands JSON file (defaults to built-in brands)."
    ),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
) -> None:
    """Re-file messages under their brand labels, one sender at a time.

    Reads the brand-label review CSVs, groups the deleted labels by
    sender address, and for each sender lists its messages
    (``from:{address}``) and applies the brand label with
    ``batchModify``. Senders run newest first. The archive check
    writes any recent message that is not in the local archive yet.
    """
    archive_since = _validate_archive_since(archive_since)
    remove = _parse_remove_labels(remove_labels)
    try:
        plan = build_relabel_plan(
            review_dir,
            exports_dir,
            remove_labels=remove,
            archive_check=archive_check,
            archive_since=archive_since,
        )
    except FileNotFoundError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if sender is not None:
        wanted = sender.casefold()
        matched = [op for op in plan.senders if op.sender.casefold() == wanted]
        if not matched:
            raise typer.BadParameter(f"sender not in the plan: {sender!r}")
        plan.senders = matched
    if limit is not None:
        plan.senders = plan.senders[:limit]
    if plan_output is not None:
        written = write_plan_csv(plan, plan_output)
        typer.echo(f"Plan written to {written}")
    for line in plan_summary(plan):
        typer.echo(line)
    if dry_run:
        typer.echo("\nDry run — no API calls were made.")
        return
    typer.echo("\nApplying the plan...")
    result = apply_relabel_plan(
        get_gmail_service(),
        plan,
        brands_path=brands_path,
        exports_dir=exports_dir,
        save_eml=save_eml,
    )
    typer.echo(
        f"\n{result.senders} sender(s), {result.labeled:,} message(s) "
        f"labelled, {result.created} brand label(s) created, "
        f"{result.archived} message(s) archived."
    )
    if result.skipped:
        typer.echo(f"{len(result.skipped)} skipped:")
        for note in result.skipped[:20]:
            typer.echo(f"  {note}")
        if len(result.skipped) > 20:
            typer.echo(f"  ... and {len(result.skipped) - 20} more")


@app.command()
def extract_deals(
    sender: str | None = typer.Option(
        None,
        "--sender",
        help=(
            "Only extract from this sender address (default: "
            "Slickdeals, both deals@d.slickdeals.net and "
            "deals@da.slickdeals.net)."
        ),
    ),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    derived_dir: Path | None = typer.Option(
        None,
        "--derived-dir",
        help="Derived root for the deal extracts (default: <parent of "
        "exports-dir>/derived).",
    ),
) -> None:
    """Extract deal listings from archived Slickdeals digests.

    Scans the archived reports under the exports dir for the
    sender, parses each message's saved .eml plain-text part for
    deal blocks (store, title, deal price, list price, score,
    link), and writes one CSV and one JSON under
    ``derived/deals/``. Local only — no Gmail API calls. The same
    deal repeating across digests is one row per occurrence, with
    the source email's date and message id on each row. Two honest
    limits: the links are Slickdeals tracking redirects, kept
    as-is, and the prices are point-in-time — a digest from last
    week is a price-history record, not a live deal.
    """
    senders = [sender] if sender is not None else list(DEFAULT_SENDERS)
    for address in senders:
        if parser_for_sender(address) is None:
            raise typer.BadParameter(
                f"no deal parser for sender: {address!r} "
                f"(parsers exist for {', '.join(DEFAULT_SENDERS)})"
            )
    typer.echo(f"Extracting deals from {', '.join(senders)}...")
    deals, stats = extract_deals_from_exports(exports_dir, senders)
    csv_path, json_path = deals_output_paths(
        resolve_derived_dir(exports_dir, derived_dir), senders
    )
    write_deals_csv(deals, csv_path)
    write_deals_json(deals, json_path)
    for line in extract_summary(stats):
        typer.echo(line)
    typer.echo(f"\n{len(deals):,} deal(s) saved to {csv_path} and {json_path}")
    logger.info(
        "Extracted %d deal(s) from %d message(s); CSV %s, JSON %s",
        len(deals),
        stats.matched,
        csv_path,
        json_path,
    )


if __name__ == "__main__":
    app()
