"""Non-destructive tags on reports, in a sidecar database.

Tags are the investigator's workspace — "Relevant", "Privileged",
"Reviewed", "Follow-up" — and they never touch the evidence: the
report files, the ``.mbox``, and ``index.db`` are all read-only as
far as tagging is concerned. The tags live in ``exports/tags.db``,
keyed by report path, so an index rebuild (which deletes and
recreates ``index.db``) cannot wipe them, and deleting the index
loses nothing the investigator added.

Tagging is idempotent: adding a tag that is already there, or
removing one that is not, reports the fact and exits 0. Tags compare
case-insensitively: ``Relevant`` and ``relevant`` are the same tag.
A report must exist under the exports directory to be tagged.
"""

from __future__ import annotations

from pathlib import Path

import typer

from ..annotations import (
    add_tag,
    default_tags_db_path,
    list_tags,
    remove_tag,
    reports_for_tag,
    tags_for_report,
)

app = typer.Typer(help="Tag reports without touching the evidence.")


def _resolve_db(exports_dir: Path, db: Path | None) -> Path:
    return db if db is not None else default_tags_db_path(exports_dir)


def _resolve_report(exports_dir: Path, report: Path) -> str:
    """A report argument as its path relative to the exports dir.

    Accepts a path relative to the exports dir (as ``index search``
    prints it) or an absolute path inside it. Anything else — outside
    the exports dir, or not a file — is an error, not a dangling tag.
    """
    candidate = report if report.is_absolute() else exports_dir / report
    try:
        relative = candidate.resolve().relative_to(exports_dir.resolve())
    except ValueError:
        relative = None
    if relative is None or not (exports_dir / relative).is_file():
        typer.echo(f"Error: no such report under {exports_dir}: {report}", err=True)
        raise typer.Exit(code=1)
    return relative.as_posix()


def _handle_error(exc: Exception) -> None:
    typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(code=1)


@app.command()
def add(
    report: Path = typer.Argument(..., help="Report to tag, relative to exports."),
    tag: str = typer.Argument(..., help="Tag to apply."),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Tags path (default: <exports-dir>/tags.db)."
    ),
) -> None:
    """Tag a report."""
    db_path = _resolve_db(exports_dir, db)
    rel = _resolve_report(exports_dir, report)
    try:
        added = add_tag(db_path, rel, tag)
    except ValueError as exc:
        _handle_error(exc)
        return
    if added:
        typer.echo(f"Tagged {rel} as {tag.strip()}.")
    else:
        typer.echo(f"{rel} is already tagged {tag.strip()}.")


@app.command()
def remove(
    report: Path = typer.Argument(..., help="Report to untag, relative to exports."),
    tag: str = typer.Argument(..., help="Tag to remove."),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Tags path (default: <exports-dir>/tags.db)."
    ),
) -> None:
    """Remove a tag from a report."""
    db_path = _resolve_db(exports_dir, db)
    rel = _resolve_report(exports_dir, report)
    try:
        removed = remove_tag(db_path, rel, tag)
    except ValueError as exc:
        _handle_error(exc)
        return
    if removed:
        typer.echo(f"Removed tag {tag.strip()} from {rel}.")
    else:
        typer.echo(f"{rel} is not tagged {tag.strip()}.")


@app.command()
def show(
    report: Path = typer.Argument(..., help="Report to inspect, relative to exports."),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Tags path (default: <exports-dir>/tags.db)."
    ),
) -> None:
    """List the tags on one report."""
    db_path = _resolve_db(exports_dir, db)
    rel = _resolve_report(exports_dir, report)
    tags = tags_for_report(db_path, rel)
    if not tags:
        typer.echo(f"{rel} has no tags.")
        return
    for tag in tags:
        typer.echo(tag)


@app.command(name="list")
def list_command(
    tag: str | None = typer.Option(
        None, "--tag", help="Only the reports carrying this tag."
    ),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Tags path (default: <exports-dir>/tags.db)."
    ),
) -> None:
    """List all tags with their counts, or the reports carrying one tag."""
    db_path = _resolve_db(exports_dir, db)
    if tag is not None:
        try:
            reports = reports_for_tag(db_path, tag)
        except ValueError as exc:
            _handle_error(exc)
            return
        if not reports:
            typer.echo(f"No reports tagged {tag.strip()}.")
            return
        for report in reports:
            typer.echo(report)
        return
    tags = list_tags(db_path)
    if not tags:
        typer.echo("No tags yet.")
        return
    for name, count in tags:
        typer.echo(f"{name}: {count}")
