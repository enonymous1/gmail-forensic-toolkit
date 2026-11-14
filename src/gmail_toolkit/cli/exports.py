"""Move derived outputs from under ``exports/`` to the derived root."""

from __future__ import annotations

from pathlib import Path

import typer

from ..exports_migrate import (
    apply_migrate_plan,
    build_migrate_plan,
    migrate_plan_summary,
    write_migrate_plan_csv,
)

app = typer.Typer(help="Move derived outputs to the derived root.")


@app.command()
def migrate(
    exports_dir: Path = typer.Option(
        Path("exports"),
        "--exports-dir",
        help="Directory holding the message reports (and the derived "
        "subdirectories to move).",
    ),
    derived_dir: Path | None = typer.Option(
        None,
        "--derived-dir",
        help="Where the derived outputs go (default: <parent of exports-dir>/derived).",
    ),
    plan_output: Path | None = typer.Option(
        None,
        "--plan-output",
        help=(
            "Write the full plan to this CSV (one row per file: "
            "operation, source, destination, bytes) so the move can "
            "be reviewed before an apply."
        ),
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help=(
            "Execute the plan: copy each file to the derived root, "
            "verify it by size, then delete the source. Without it, "
            "only the plan is printed (and written, with "
            "--plan-output) and nothing moves."
        ),
    ),
) -> None:
    """Move ``labels/`` and ``deals/`` out of ``exports/`` into ``derived/``.

    The derived aggregates used to live inside the message archive;
    this moves them to their own root at the same relative paths, so
    ``exports/labels/labels.json`` becomes
    ``derived/labels/labels.json``. A destination file is never
    overwritten — a collision is skipped and both copies stay for
    the user to resolve. The old directories come down only when
    nothing is left in them. ``index.db`` and ``tags.db`` stay under
    ``exports/``; they are not part of this move.
    """
    try:
        plan = build_migrate_plan(exports_dir, derived_dir)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if plan_output is not None:
        written = write_migrate_plan_csv(plan, plan_output)
        typer.echo(f"Plan written to {written}")
    for line in migrate_plan_summary(plan):
        typer.echo(line)
    if plan.is_empty:
        return
    if not apply:
        typer.echo("\nPlan only — re-run with --apply to execute it.")
        return
    typer.echo("\nApplying the plan...")
    result = apply_migrate_plan(plan)
    typer.echo(
        f"\n{result.moved} file(s) moved ({result.moved_bytes:,} bytes), "
        f"{result.skipped_collisions} collision(s) skipped, "
        f"{len(result.removed_dirs)} director(ies) removed."
    )
    if result.removed_dirs:
        for directory in result.removed_dirs:
            typer.echo(f"  removed {directory}")
    if result.remaining:
        typer.echo(f"{len(result.remaining)} file(s) left under {exports_dir}:")
        for path in result.remaining[:20]:
            typer.echo(f"  {path}")
        if len(result.remaining) > 20:
            typer.echo(f"  ... and {len(result.remaining) - 20} more")
    if result.failed:
        typer.echo(f"{len(result.failed)} failed:")
        for note in result.failed[:20]:
            typer.echo(f"  {note}")
        if len(result.failed) > 20:
            typer.echo(f"  ... and {len(result.failed) - 20} more")


if __name__ == "__main__":
    app()
