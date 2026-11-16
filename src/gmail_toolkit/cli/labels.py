"""Export the Gmail label inventory as JSON.

Carried over from ``ss-gmail``'s label utilities, which wrote one JSON
file per label under a hardcoded macOS path and joined them with a
separate script. Here the list response and the per-label details are
both plain JSON under ``derived/labels/`` in the working directory, and
no sender, message, or calendar data is involved: this is read-only.
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import typer

from ..auth import get_gmail_service
from ..gmail_api import fetch_label_details, list_labels
from ..index_db import (
    count_labels_from_index,
    count_labels_from_reports,
    repair_report_labels,
)
from ..paths import (
    ensure_directory,
    resolve_derived_dir,
    sanitize_filename,
    write_text_atomic,
)
from ..services import GmailService

logger = logging.getLogger(__name__)

app = typer.Typer(help="Export the Gmail label inventory as JSON.")

# Gmail's built-in labels, as returned by the API's list response.
# Anything else in a Takeout is a user label.
SYSTEM_LABELS = frozenset(
    {
        "CATEGORY_FORUMS",
        "CATEGORY_PERSONAL",
        "CATEGORY_PROMOTIONS",
        "CATEGORY_SOCIAL",
        "CATEGORY_UPDATES",
        "CHAT",
        "DRAFT",
        "IMPORTANT",
        "INBOX",
        "SENT",
        "SPAM",
        "STARRED",
        "TRASH",
    }
)


def _print_table(labels: list[dict], details: dict[str, dict] | None = None) -> None:
    typer.echo(f"{'Name':<40} | {'ID':<20} | {'Type':<10} | Messages")
    typer.echo("-" * 80)
    for label in labels:
        detail = (details or {}).get(str(label.get("id", "")), label)
        total = detail.get("messagesTotal")
        typer.echo(
            f"{str(label.get('name', ''))[:40]:<40} | "
            f"{str(label.get('id', ''))[:20]:<20} | "
            f"{str(label.get('type', ''))[:10]:<10} | "
            f"{total if total is not None else '-'}"
        )


def _snapshot_path(path: Path) -> Path:
    """Timestamped copy location for *path*: ``<parent>/snapshots/<stamp>/<name>``.

    The latest file stays at the path the viewer and the filters
    commands read; the snapshot is the history, one directory per
    run, so a label change can be diffed against the previous run.
    """
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    return path.parent / "snapshots" / stamp / path.name


def _write_snapshot(path: Path) -> Path:
    """Copy a just-written file or directory to its snapshot; return the copy."""
    snapshot = _snapshot_path(path)
    ensure_directory(snapshot.parent)
    if path.is_dir():
        shutil.copytree(path, snapshot, dirs_exist_ok=True)
    else:
        shutil.copy2(path, snapshot)
    return snapshot


def export_inventory(service: GmailService, output: Path) -> int:
    """List every label, write the list response to *output*, return the count.

    Also leaves a timestamped snapshot beside it (see
    :func:`_snapshot_path`); the file at *output* stays the latest,
    which is what the viewer and the filters commands read.
    """
    labels = list_labels(service)
    _print_table(labels)
    ensure_directory(output.parent)
    write_text_atomic(output, json.dumps(labels, indent=2))
    snapshot = _write_snapshot(output)
    typer.echo(f"\n{len(labels)} label(s) saved to {output}")
    typer.echo(f"Snapshot: {snapshot}")
    logger.info("Label inventory saved to %s (snapshot %s)", output, snapshot)
    return len(labels)


def export_details(service: GmailService, output_dir: Path) -> tuple[int, int]:
    """Fetch every label's detail and write one JSON file per label.

    Also writes ``joined_label_details.json`` in the same directory: the
    combined array, matching the join step the old project ran separately.
    Returns ``(fetched, skipped)``; labels whose detail request fails are
    skipped and counted.
    """
    labels = list_labels(service)
    ensure_directory(output_dir)

    fetched = fetch_label_details(service, labels)
    by_id = {str(detail.get("id", "")): detail for detail in fetched}
    for detail in fetched:
        filename = f"{sanitize_filename(str(detail.get('id', 'label')))}.json"
        write_text_atomic(output_dir / filename, json.dumps(detail, indent=2))
    joined_path = output_dir / "joined_label_details.json"
    write_text_atomic(joined_path, json.dumps(fetched, indent=2))

    _print_table(labels, by_id)
    skipped = len(labels) - len(fetched)
    snapshot = _write_snapshot(output_dir)
    typer.echo(
        f"\n{len(fetched)} label detail(s) saved to {output_dir}"
        + (f" ({skipped} skipped)" if skipped else "")
        + f"; joined file: {joined_path}"
    )
    typer.echo(f"Snapshot: {snapshot}")
    logger.info("Label details saved to %s (snapshot %s)", output_dir, snapshot)
    return len(fetched), skipped


@app.command()
def inventory(
    output: Path | None = typer.Option(
        None,
        "--output",
        help="Where to write the label list JSON (default: "
        "<derived-dir>/labels/labels.json). A timestamped "
        "snapshot is also left under <parent>/snapshots/<timestamp>/; "
        "the file here stays the latest.",
    ),
    derived_dir: Path | None = typer.Option(
        None,
        "--derived-dir",
        help="Derived root holding the label outputs (default: "
        "derived in the working directory).",
    ),
) -> None:
    """List every label and write the list response to JSON."""
    target = output or (
        resolve_derived_dir(Path("exports"), derived_dir) / "labels" / "labels.json"
    )
    export_inventory(get_gmail_service(), target)


@app.command()
def details(
    output_dir: Path | None = typer.Option(
        None,
        "--output-dir",
        help="Directory for one JSON file per label plus the joined file "
        "(default: <derived-dir>/labels/details). "
        "A timestamped snapshot is also left under "
        "<parent>/snapshots/<timestamp>/; the directory here stays the latest.",
    ),
    derived_dir: Path | None = typer.Option(
        None,
        "--derived-dir",
        help="Derived root holding the label outputs (default: "
        "derived in the working directory).",
    ),
) -> None:
    """Fetch every label's detail and write one JSON file per label.

    Also writes ``joined_label_details.json`` in the same directory: the
    combined array, matching the join step the old project ran separately.
    Labels whose detail request fails are skipped and counted.
    """
    target = output_dir or (
        resolve_derived_dir(Path("exports"), derived_dir) / "labels" / "details"
    )
    export_details(get_gmail_service(), target)


def _normalize_system_label(name: str) -> str:
    """Map a Takeout display name to the API's system-label ID form.

    Takeout carries display names (``Category Promotions``, ``Inbox``),
    while the API's system labels are IDs (``CATEGORY_PROMOTIONS``,
    ``INBOX``). Uppercasing and underscoring the spaces bridges them,
    so a from-takeout inventory types its system labels correctly.
    Names that are not system labels (``Archived``, ``Unread``,
    ``Category Bills``) stay unmatched and therefore ``user``.
    """
    return name.upper().replace(" ", "_")


def build_takeout_inventory(counts: dict[str, int]) -> list[dict[str, Any]]:
    """Turn label name -> message count into a labels.json inventory.

    The shape matches the Gmail API list response the ``inventory``
    command writes, so the viewer and the index read it unchanged.
    Takeout carries label names, not Gmail's opaque IDs, so ``id`` is
    the name; ``messagesUnread`` is not recorded by an import, so it
    is None.
    """
    return [
        {
            "id": name,
            "name": name,
            "type": (
                "system" if _normalize_system_label(name) in SYSTEM_LABELS else "user"
            ),
            "messagesTotal": count,
            "messagesUnread": None,
        }
        for name, count in sorted(counts.items())
    ]


@app.command("from-takeout")
def from_takeout(
    exports_dir: Path = typer.Option(
        Path("exports"),
        "--exports-dir",
        help="Directory holding the imported reports (and index.db).",
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        help="Where to write the inventory JSON"
        " (default: <derived-dir>/labels/labels.json).",
    ),
    derived_dir: Path | None = typer.Option(
        None,
        "--derived-dir",
        help="Derived root holding the label outputs (default: "
        "<parent of exports-dir>/derived).",
    ),
) -> None:
    """Build the label inventory from the imported Takeout, offline.

    Counts the Labels recorded in each report's frontmatter (from the
    X-Gmail-Labels header). Uses the search index when it exists — a
    single query — and otherwise walks the reports. No Gmail API call.
    """
    if not exports_dir.is_dir():
        raise typer.BadParameter(f"No exports directory: {exports_dir}")
    target = output or (
        resolve_derived_dir(exports_dir, derived_dir) / "labels" / "labels.json"
    )
    counts = count_labels_from_index(exports_dir / "index.db")
    if counts is not None:
        source = f"index {exports_dir / 'index.db'}"
        skipped = 0
    else:
        counts, skipped = count_labels_from_reports(exports_dir)
        source = f"reports under {exports_dir}"
    labels = build_takeout_inventory(counts)
    _print_table(labels)
    ensure_directory(target.parent)
    write_text_atomic(target, json.dumps(labels, indent=2))
    snapshot = _write_snapshot(target)
    typer.echo(f"\n{len(labels)} label(s) saved to {target} (from {source})")
    typer.echo(f"Snapshot: {snapshot}")
    logger.info("Takeout label inventory saved to %s (snapshot %s)", target, snapshot)
    if skipped:
        typer.echo(f"{skipped} report(s) could not be read and were skipped.")
    typer.echo("Note: unread counts are not recorded by an import, so they are blank.")
    typer.echo("Run `index update` to load this inventory into the search index.")


def _make_repair_progress(verb: str) -> Callable[[int, int], None]:
    """A progress reporter for ``labels repair``.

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
def repair(
    exports_dir: Path = typer.Option(
        Path("exports"),
        "--exports-dir",
        help="Directory holding the imported reports.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report what would change without writing anything.",
    ),
    limit: int | None = typer.Option(
        None,
        "--limit",
        help="Repair at most N reports (trial on a subset).",
    ),
    workers: int = typer.Option(
        1,
        "--workers",
        help="Repair in N worker processes (default 1 = sequential).",
    ),
    quiet: bool = typer.Option(
        False,
        "--quiet",
        help="Suppress progress output (the summary still prints).",
    ),
) -> None:
    """Repair CSV-mangled Labels in the imported reports.

    Reports imported before 2.26.0 carry labels split naively on ",",
    so a label containing a comma or a double-quote came out as
    fragments. This joins each report's fragments back into the
    original header and re-parses it, rewriting only the Labels block
    in the frontmatter. Run `index update` afterwards to load the
    corrected labels into the search index.
    """
    if not exports_dir.is_dir():
        raise typer.BadParameter(f"No exports directory: {exports_dir}")
    if limit is not None and limit < 1:
        raise typer.BadParameter("--limit needs at least 1")
    if workers < 1:
        raise typer.BadParameter("--workers needs at least 1")
    result = repair_report_labels(
        exports_dir,
        dry_run=dry_run,
        limit=limit,
        progress=None if quiet else _make_repair_progress("Repairing"),
        workers=workers,
    )
    for sample in result["samples"]:
        typer.echo(f"{sample['report']}:")
        typer.echo(f"  old: {sample['old']}")
        typer.echo(f"  new: {sample['new']}")
    verb = "would change" if dry_run else "changed"
    typer.echo(
        f"\n{result['checked']} report(s) checked, {result['changed']} {verb}, "
        f"{result['unchanged']} unchanged, {result['skipped']} skipped, "
        f"{result['failed']} failed."
    )
    if result["failures"]:
        typer.echo(f"\n{len(result['failures'])} failed:")
        for failure in result["failures"]:
            typer.echo(f"  {failure['report']}: {failure['reason']}")
    if dry_run:
        typer.echo("Dry run — nothing was written.")
    elif result["changed"]:
        typer.echo(
            "Run `index update` to load the corrected labels into the search index."
        )


@app.command()
def cleanup(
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
    renames_only: bool = typer.Option(
        False,
        "--renames-only",
        help=(
            "Only rename the per-sender labels to their brand names "
            "(1 PATCH each). No creates, no deletes — the least-damaging "
            "leg first; the messages keep the label, just under its new "
            "name."
        ),
    ),
    plan_output: Path | None = typer.Option(
        None,
        "--plan-output",
        help=(
            "Write the full plan to this CSV (one row per operation: "
            "old label, new label, message count) so the changes can "
            "be reviewed before an apply. Written in a dry run and "
            "before a live apply, and it only lists the legs that "
            "will run — with --renames-only, just the renames."
        ),
    ),
) -> None:
    """Clean up labels to one per brand, from the review CSVs.

    Renames a brand's single per-sender label to the brand name (its
    messages keep the label), deletes the remaining per-sender and
    sub-labels, and creates the brand labels that are missing. This
    deals only with labels: the messages under a deleted label keep
    the mail but lose the brand filing, and re-filing them is the
    messages module's job. Re-point the filters to the brand labels
    before running this, or new mail re-creates the per-sender label.
    """
    from ..labels_cleanup import (
        apply_cleanup_plan,
        build_cleanup_plan,
        plan_summary,
        write_plan_csv,
    )

    try:
        plan = build_cleanup_plan(review_dir)
    except FileNotFoundError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if plan_output is not None:
        written = write_plan_csv(plan, plan_output, renames_only=renames_only)
        typer.echo(f"Plan written to {written}")
    for line in plan_summary(plan, renames_only=renames_only):
        typer.echo(line)
    if dry_run:
        typer.echo("\nDry run — no API calls were made.")
        return
    typer.echo("\nApplying the plan...")
    result = apply_cleanup_plan(get_gmail_service(), plan, renames_only=renames_only)
    typer.echo(
        f"\n{result.renamed} renamed, {result.deleted} deleted, "
        f"{result.created} created."
    )
    if result.skipped:
        typer.echo(f"{len(result.skipped)} skipped:")
        for note in result.skipped[:20]:
            typer.echo(f"  {note}")
        if len(result.skipped) > 20:
            typer.echo(f"  ... and {len(result.skipped) - 20} more")


@app.command()
def merge(
    plan_output: Path | None = typer.Option(
        None,
        "--plan-output",
        help=(
            "Write the full plan to this CSV (one row per operation: "
            "survivor, loser, message count) so the changes can be "
            "reviewed before an apply."
        ),
    ),
    details_path: Path | None = typer.Option(
        None,
        "--details",
        help=(
            "Joined label details JSON to take message counts from "
            "(the file `labels details` writes). Defaults to "
            "derived/labels/details/joined_label_details.json when it "
            "exists, falling back to "
            "exports/labels/details/joined_label_details.json; "
            "otherwise the counts are fetched live for every label."
        ),
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help=(
            "Execute the plan: move each loser label's messages to "
            "its survivor with batchModify, then delete the loser. "
            "Without it, only the plan is printed (and written, with "
            "--plan-output) and nothing changes."
        ),
    ),
) -> None:
    """Merge duplicate labels into one canonical label per brand.

    Detects the pairs from the live label list (two labels that
    normalize to the same name: the same brand under two spellings,
    e.g. ``Home Depot`` and ``Homedepot``), moves each loser label's
    messages to the survivor, and deletes the loser. The survivor is
    the canonical spelling (see ``branding.CANONICAL_BRAND_NAMES``),
    so the pair cannot re-form on the next relabel or archive run.
    Every other empty user label is deleted too; empty system labels
    are excluded and named in the plan. A label Gmail refuses with
    HTTP 400 or 404 is skipped with a note and the run continues, so
    one bad label cannot abort the rest. Each delete re-checks the
    label is still empty before deleting it.
    """
    from ..labels_merge import (
        apply_merge_plan,
        build_merge_plan,
        merge_plan_summary,
        write_merge_plan_csv,
    )

    service = get_gmail_service()
    try:
        plan = build_merge_plan(service, details_path=details_path)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if plan_output is not None:
        written = write_merge_plan_csv(plan, plan_output)
        typer.echo(f"Plan written to {written}")
    for line in merge_plan_summary(plan):
        typer.echo(line)
    if not plan.merges and not plan.deletes and not plan.empty_deletes:
        return
    if not apply:
        typer.echo("\nPlan only — re-run with --apply to execute it.")
        return
    typer.echo("\nApplying the plan...")
    result = apply_merge_plan(service, plan)
    typer.echo(
        f"\n{result.moved:,} message(s) moved, {result.merged} label(s) "
        f"merged, {result.deleted} label(s) deleted."
    )
    if result.skipped:
        typer.echo(f"{len(result.skipped)} skipped:")
        for note in result.skipped[:20]:
            typer.echo(f"  {note}")
        if len(result.skipped) > 20:
            typer.echo(f"  ... and {len(result.skipped) - 20} more")


@app.command()
def verify(
    exports_dir: Path = typer.Option(
        Path("exports"),
        "--exports-dir",
        help="Directory holding the imported reports (one folder per brand).",
    ),
    plan_output: Path | None = typer.Option(
        None,
        "--plan-output",
        help=(
            "Write every row to this CSV (columns: class, directory, "
            "label, normalized_key) so the full list can be reviewed."
        ),
    ),
) -> None:
    """Check the live labels match the export brand folders.

    Read-only: one ``labels.list`` call (1 quota unit) plus a scan of
    the top-level directories under ``--exports-dir``. Prints the
    counts per class — exact matches, name drift (same normalized
    name, different spelling), collisions (one key, several members),
    folders with no live label, live labels with no folder — and
    every drift, collision, and orphan-folder row. Only the first 20
    label-no-folder rows print; ``--plan-output`` writes every row
    to a CSV. Counts are deliberately not compared: the details file
    is a point-in-time snapshot, so they drift legitimately after
    any archive run.
    """
    from ..labels_verify import (
        build_verify_report,
        verify_summary,
        write_verify_plan_csv,
    )

    service = get_gmail_service()
    try:
        report = build_verify_report(service, exports_dir)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if plan_output is not None:
        written = write_verify_plan_csv(report, plan_output)
        typer.echo(f"Plan written to {written}")
    for line in verify_summary(report):
        typer.echo(line)


@app.command("rename-folders")
def rename_folders(
    exports_dir: Path = typer.Option(
        Path("exports"),
        "--exports-dir",
        help="Directory holding the imported reports (one folder per brand).",
    ),
    plan_output: Path | None = typer.Option(
        None,
        "--plan-output",
        help=(
            "Write the plan to this CSV (columns: directory, label, "
            "normalized_key, reports, frontmatter_old_brand) so it can "
            "be reviewed before an apply."
        ),
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help=(
            "Execute the plan: rename each drifted folder to its live "
            "label's spelling. Without it, only the plan is printed "
            "(and written, with --plan-output) and nothing changes."
        ),
    ),
) -> None:
    """Rename brand folders to their live label's spelling.

    The drift ``labels verify`` finds — a folder carrying the
    pre-merge spelling while the live label moved on (``Homedepot``
    vs ``Home Depot``) — splits the brand across two folders on the
    next archive run, since new reports file under the canonical
    name. This renames the folder to the label. It defaults to the
    plan (printed, and written to CSV with ``--plan-output``); only
    ``--apply`` executes it. The plan is recomputed from the live
    labels and the disk on every run, and an apply re-checks each
    folder against the live labels before renaming it, so a stale
    plan cannot move the wrong thing. A folder whose destination is
    already a different directory is skipped with both folders left
    in place; a case-only rename (``GitHub`` -> ``Github``) is not
    a collision. Folders are renamed only — the reports inside
    still carry the old spelling in their Brand frontmatter, and
    ``labels repair`` does not re-derive Brand. Run
    ``gmail-toolkit index update`` afterwards: the index stores
    report paths.
    """
    from ..labels_rename_folders import (
        apply_rename_plan,
        build_rename_plan,
        rename_plan_summary,
        write_rename_plan_csv,
    )

    service = get_gmail_service()
    try:
        plan = build_rename_plan(service, exports_dir)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if plan_output is not None:
        written = write_rename_plan_csv(plan, plan_output)
        typer.echo(f"Plan written to {written}")
    for line in rename_plan_summary(plan):
        typer.echo(line)
    if not plan.renames and not plan.skipped:
        return
    if not apply:
        typer.echo("\nPlan only — re-run with --apply to execute it.")
        return
    typer.echo("\nApplying the plan...")
    result = apply_rename_plan(service, plan)
    typer.echo(
        f"\n{result.renamed} folder(s) renamed, "
        f"{len(result.skipped)} skipped, {len(result.failed)} failed."
    )
    if result.skipped:
        typer.echo(f"{len(result.skipped)} skipped:")
        for note in result.skipped[:20]:
            typer.echo(f"  {note}")
        if len(result.skipped) > 20:
            typer.echo(f"  ... and {len(result.skipped) - 20} more")
    if result.failed:
        typer.echo(f"{len(result.failed)} failed:")
        for note in result.failed[:20]:
            typer.echo(f"  {note}")
        if len(result.failed) > 20:
            typer.echo(f"  ... and {len(result.failed) - 20} more")
    if result.renamed:
        typer.echo(
            "Run `gmail-toolkit index update` to load the new paths "
            "into the search index."
        )
    if result.skipped or result.failed:
        raise typer.Exit(code=1)


@app.command("cleanup-senders")
def cleanup_senders(
    plan_output: Path | None = typer.Option(
        None,
        "--plan-output",
        help=(
            "Write the plan to this CSV (columns: label, "
            "target_brand, target_label, target_is_new, "
            "target_has_folder, messages) so it can be reviewed "
            "before an apply."
        ),
    ),
    brands_path: Path | None = typer.Option(
        None, "--brands", help="Brands JSON file (defaults to built-in brands)."
    ),
    exports_dir: Path = typer.Option(
        Path("exports"),
        "--exports-dir",
        help=(
            "Root directory for exports, used to check whether each "
            "target brand has an export folder."
        ),
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help=(
            "Execute the plan: re-derive each oddball's messages to "
            "their brand labels and delete the oddball. Without it, "
            "only the plan is printed (and written, with "
            "--plan-output) and nothing changes."
        ),
    ),
) -> None:
    """Clean up the sender-string labels to the brand structure.

    Detects the live labels whose name is a sender's full From
    header — a quoted display name followed by an angle-bracketed
    address, e.g. `"Sweet, Becky" <BSweet@novec.com>` or
    `Games/"Blizzard Entertainment, Inc" <noreply@em.blizzard.com>`.
    Unquoted sender labels (`Mary <mary@example.com>`) are a
    different population and are left alone. For each oddball the
    plan lists its messages, fetches each sender, and derives the
    brand per message with the relabel's `resolve_brand` path —
    the address embedded in the label name is never trusted. Each
    message moves onto its brand label with `batchModify` (the
    label is created only when no normalized match exists live,
    so a derived `Trendsource` lands on the existing `TrendSource`
    instead of re-splitting the pair), then the oddball is deleted
    once it is empty. It defaults to the plan (printed, and
    written to CSV with `--plan-output`); only `--apply` executes
    it. An apply re-lists the live labels, re-derives, and acts
    only on oddballs still present with the same derivation,
    re-checking a moved label is empty before deleting it, so a
    stale plan cannot act wrongly. A per-label failure is skipped
    with a note and the run continues; the exit code is non-zero
    when anything was skipped or failed at apply time.
    """
    from ..labels_cleanup_senders import (
        apply_cleanup_senders_plan,
        build_cleanup_senders_plan,
        cleanup_senders_plan_summary,
        write_cleanup_senders_plan_csv,
    )

    service = get_gmail_service()
    try:
        plan = build_cleanup_senders_plan(
            service, brands_path=brands_path, exports_dir=exports_dir
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if plan_output is not None:
        written = write_cleanup_senders_plan_csv(plan, plan_output)
        typer.echo(f"Plan written to {written}")
    for line in cleanup_senders_plan_summary(plan):
        typer.echo(line)
    if not plan.groups and not plan.empty_deletes and not plan.skipped:
        return
    if not apply:
        typer.echo("\nPlan only — re-run with --apply to execute it.")
        return
    typer.echo("\nApplying the plan...")
    result = apply_cleanup_senders_plan(
        service, plan, brands_path=brands_path, exports_dir=exports_dir
    )
    typer.echo(
        f"\n{result.moved:,} message(s) moved onto "
        f"{plan.distinct_brands} brand label(s), "
        f"{len(result.created)} new label(s) created, "
        f"{result.deleted} label(s) deleted."
    )
    if result.skipped:
        typer.echo(f"{len(result.skipped)} skipped:")
        for note in result.skipped[:20]:
            typer.echo(f"  {note}")
        if len(result.skipped) > 20:
            typer.echo(f"  ... and {len(result.skipped) - 20} more")
    if result.failed:
        typer.echo(f"{len(result.failed)} failed:")
        for note in result.failed[:20]:
            typer.echo(f"  {note}")
        if len(result.failed) > 20:
            typer.echo(f"  ... and {len(result.failed) - 20} more")
    if result.skipped or result.failed:
        raise typer.Exit(code=1)


@app.command("rederive-brands")
def rederive_brands(
    exports_dir: Path = typer.Option(
        Path("exports"),
        "--exports-dir",
        help="Directory holding the imported reports (one folder per brand).",
    ),
    plan_output: Path | None = typer.Option(
        None,
        "--plan-output",
        help=(
            "Write the plan to this CSV (columns: folder, old_brand, "
            "new_brand, reports) so it can be reviewed before an "
            "apply."
        ),
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help=(
            "Execute the plan: rewrite the Brand line in each "
            "mismatched report's frontmatter to its folder's name. "
            "Without it, only the plan is printed (and written, with "
            "--plan-output) and nothing changes."
        ),
    ),
) -> None:
    """Re-derive the frontmatter Brand in reports from the folder name.

    `labels rename-folders` renamed the brand folders to their live
    spellings, but the reports inside still carry the old spelling
    in their frontmatter `Brand:` field, so the viewer shows both
    spellings as separate brands. This rewrites only that line in
    each mismatched report, preserving everything else byte-for-byte.
    It is not `labels repair` (mangled Labels blocks only) and not
    the index-level `_rederive_brands` (index rows only) — this one
    fixes the files. It defaults to the plan, grouped by folder
    (printed, and written to CSV with `--plan-output`); only
    `--apply` executes it. The plan lists every Brand/folder
    mismatch it finds, not just the renamed folders, so review it
    before applying. A per-file failure is skipped with a note and
    the run continues; the exit code is non-zero when anything
    failed. No Gmail calls — local only. Run
    `gmail-toolkit index update` afterwards: the index stores brand
    from frontmatter.
    """
    from ..labels_rederive_brands import (
        apply_rederive_plan,
        build_rederive_plan,
        rederive_plan_summary,
        write_rederive_plan_csv,
    )

    try:
        plan = build_rederive_plan(exports_dir)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if plan_output is not None:
        written = write_rederive_plan_csv(plan, plan_output)
        typer.echo(f"Plan written to {written}")
    for line in rederive_plan_summary(plan):
        typer.echo(line)
    if not plan.folders:
        return
    if not apply:
        typer.echo("\nPlan only — re-run with --apply to execute it.")
        return
    typer.echo("\nApplying the plan...")
    result = apply_rederive_plan(plan)
    typer.echo(
        f"\n{result.changed} report(s) rewritten, "
        f"{len(result.skipped)} skipped, {len(result.failed)} failed."
    )
    if result.skipped:
        typer.echo(f"{len(result.skipped)} skipped:")
        for note in result.skipped[:20]:
            typer.echo(f"  {note}")
        if len(result.skipped) > 20:
            typer.echo(f"  ... and {len(result.skipped) - 20} more")
    if result.failed:
        typer.echo(f"{len(result.failed)} failed:")
        for note in result.failed[:20]:
            typer.echo(f"  {note}")
        if len(result.failed) > 20:
            typer.echo(f"  ... and {len(result.failed) - 20} more")
    if result.changed:
        typer.echo(
            "Run `gmail-toolkit index update` to load the corrected "
            "brands into the search index."
        )
    if result.failed:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
