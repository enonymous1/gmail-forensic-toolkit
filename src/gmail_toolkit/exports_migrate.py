"""Move derived outputs from under ``exports/`` to the derived root.

The message archive lives in ``exports/`` (one directory per brand,
hundreds of thousands of reports); the derived aggregates — the label
inventory and the deal extracts — used to live inside it as
``exports/labels/`` and ``exports/deals/``, two folders among thousands
in a file browser. They belong in ``derived/``, the sibling root, and
this module moves them there.

The move is plan-first, mirroring ``labels merge``: build the plan
from the filesystem, print it (and write it with ``--plan-output``),
and only ``--apply`` executes. Every file is copied, verified by size,
and only then deleted from its old location; a destination file is
never overwritten — a collision is skipped and reported, and both
copies stay for the user to resolve. The old directories come down
only when nothing is left in them. ``index.db`` and ``tags.db`` stay
under ``exports/``: they are single top-level files, already findable,
and the index is the viewer's primary lookup.
"""

from __future__ import annotations

import csv
import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .paths import default_derived_dir

logger = logging.getLogger(__name__)

# The aggregate subdirectories that move. Deliberately not index.db /
# tags.db (single top-level files, already findable) and not filters/
# or calendar/ (later migrations, if the user wants them).
MOVED_DIRS = ("labels", "deals")


@dataclass(frozen=True)
class MigrateItem:
    """One file to move: source, destination, and its size in bytes."""

    source: Path
    destination: Path
    size_bytes: int


@dataclass
class MigratePlan:
    """What a migrate run would do, and where it was computed from."""

    exports_dir: Path
    derived_dir: Path
    moves: list[MigrateItem] = field(default_factory=list)
    collisions: list[MigrateItem] = field(default_factory=list)
    absent_dirs: list[str] = field(default_factory=list)
    empty_dirs: list[Path] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        """Bytes the planned moves would carry."""
        return sum(item.size_bytes for item in self.moves)

    @property
    def is_empty(self) -> bool:
        """True when there is nothing to move, skip, or remove."""
        return (
            not self.moves
            and not self.collisions
            and not self.empty_dirs
            and not self.notes
        )


@dataclass
class MigrateResult:
    """What an apply actually did."""

    moved: int = 0
    moved_bytes: int = 0
    skipped_collisions: int = 0
    removed_dirs: list[Path] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)


def _overlaps(first: Path, second: Path) -> bool:
    """True when one resolved path is the other, or contains it."""
    a = first.resolve()
    b = second.resolve()
    return a == b or a in b.parents or b in a.parents


def _iter_files(directory: Path) -> list[Path]:
    """Every file under *directory*, sorted, for a deterministic plan."""
    return sorted(p for p in directory.rglob("*") if p.is_file())


def build_migrate_plan(
    exports_dir: Path, derived_dir: Path | None = None
) -> MigratePlan:
    """Compute the migrate plan from the filesystem; no writes.

    Walks ``exports/labels/`` and ``exports/deals/`` (when they
    exist), pairing each file with its destination under the derived
    root at the same relative path. A destination that already holds
    a file is a collision: skipped, never overwritten. A source
    directory that exists but holds no files is an empty dir to
    remove. Raises ValueError when the exports dir is missing or the
    derived root overlaps it.
    """
    derived = (
        Path(derived_dir)
        if derived_dir is not None
        else default_derived_dir(exports_dir)
    )
    if not exports_dir.is_dir():
        raise ValueError(f"No exports directory: {exports_dir}")
    if _overlaps(exports_dir, derived):
        raise ValueError(
            f"Derived directory {derived} overlaps exports directory "
            f"{exports_dir}; refusing to migrate into itself."
        )
    plan = MigratePlan(exports_dir=exports_dir, derived_dir=derived)
    for name in MOVED_DIRS:
        source_dir = exports_dir / name
        destination_dir = derived / name
        if not source_dir.exists():
            plan.absent_dirs.append(name)
            continue
        if not source_dir.is_dir():
            plan.notes.append(
                f"{source_dir} is a file, not a directory; left in place."
            )
            continue
        files = _iter_files(source_dir)
        if not files:
            plan.empty_dirs.append(source_dir)
            continue
        for source in files:
            relative = source.relative_to(source_dir)
            destination = destination_dir / relative
            item = MigrateItem(
                source=source,
                destination=destination,
                size_bytes=source.stat().st_size,
            )
            if destination.exists():
                plan.collisions.append(item)
            else:
                plan.moves.append(item)
    return plan


def migrate_plan_summary(plan: MigratePlan) -> list[str]:
    """The plan as printable lines (no writes)."""
    lines = [
        "Exports migrate plan:",
        f"  from {plan.exports_dir} to {plan.derived_dir}",
    ]
    if plan.is_empty:
        lines.append(
            "  nothing to move — labels/ and deals/ are already "
            "under derived/ (or absent)."
        )
        return lines
    if plan.moves:
        lines.append(
            f"  {len(plan.moves)} file(s) to move ({plan.total_bytes:,} bytes)"
        )
    if plan.collisions:
        lines.append(
            f"  {len(plan.collisions)} collision(s) — a file already "
            f"exists at the destination, skipped, both copies left in "
            f"place:"
        )
        for item in plan.collisions[:10]:
            lines.append(f"    {item.source} -> {item.destination}")
        if len(plan.collisions) > 10:
            lines.append(f"    ... and {len(plan.collisions) - 10} more")
    for name in plan.absent_dirs:
        lines.append(f"  {name}/ absent under exports/ — nothing to move.")
    for directory in plan.empty_dirs:
        lines.append(f"  {directory} is empty — will be removed.")
    for note in plan.notes:
        lines.append(f"  note: {note}")
    return lines


def write_migrate_plan_csv(plan: MigratePlan, path: Path) -> Path:
    """Write the plan to a CSV for review before an apply.

    One row per file operation, moves first, then collisions, then
    empty-dir removals. Columns are ``operation``, ``source``,
    ``destination``, ``bytes``. The parent directory is created when
    needed. Returns the path written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["operation", "source", "destination", "bytes"]
        )
        writer.writeheader()
        for item in plan.moves:
            writer.writerow(
                {
                    "operation": "move",
                    "source": str(item.source),
                    "destination": str(item.destination),
                    "bytes": item.size_bytes,
                }
            )
        for item in plan.collisions:
            writer.writerow(
                {
                    "operation": "skip-collision",
                    "source": str(item.source),
                    "destination": str(item.destination),
                    "bytes": item.size_bytes,
                }
            )
        for directory in plan.empty_dirs:
            writer.writerow(
                {
                    "operation": "remove-empty-dir",
                    "source": str(directory),
                    "destination": "",
                    "bytes": 0,
                }
            )
    return path


def apply_migrate_plan(plan: MigratePlan) -> MigrateResult:
    """Execute the plan: copy, verify by size, then delete the source.

    A destination that appeared after the plan was built is a fresh
    collision: skipped, not overwritten. A file whose copy fails, or
    whose destination size does not match the source size at apply
    time, is left in place and recorded as failed. Old directories
    come down only when no file is left in them — a directory holding
    a skipped or failed file stays, with its remainder reported.
    """
    result = MigrateResult(skipped_collisions=len(plan.collisions))
    for item in plan.moves:
        try:
            if item.destination.exists():
                result.skipped_collisions += 1
                logger.warning(
                    "Skipped %s: %s appeared after the plan was built",
                    item.source,
                    item.destination,
                )
                continue
            source_size = item.source.stat().st_size
            item.destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item.source, item.destination)
            if item.destination.stat().st_size != source_size:
                raise OSError(
                    f"size mismatch after copy: {item.destination} is "
                    f"{item.destination.stat().st_size} bytes, "
                    f"source is {source_size}"
                )
            item.source.unlink()
            result.moved += 1
            result.moved_bytes += source_size
        except OSError as exc:
            result.failed.append(f"{item.source}: {exc}")
            logger.warning("Failed to move %s: %s", item.source, exc)
    for name in MOVED_DIRS:
        source_dir = plan.exports_dir / name
        if not source_dir.is_dir():
            continue
        remaining = [p for p in _iter_files(source_dir)]
        if not remaining:
            # Every file moved (or the dir was already empty): the
            # whole tree comes down, including empty subdirectories.
            try:
                shutil.rmtree(source_dir)
                result.removed_dirs.append(source_dir)
            except OSError as exc:
                result.failed.append(f"{source_dir}: {exc}")
        else:
            result.remaining.extend(str(p) for p in remaining)
    return result


__all__ = [
    "MOVED_DIRS",
    "MigrateItem",
    "MigratePlan",
    "MigrateResult",
    "apply_migrate_plan",
    "build_migrate_plan",
    "migrate_plan_summary",
    "write_migrate_plan_csv",
]
