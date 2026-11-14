"""Rename export brand folders to their canonical live-label spelling.

``labels verify`` found the drift: 55 brand folders still carry the
pre-merge spelling (``Homedepot``) while the live label is now
``Home Depot``. The binding itself holds — every folder matches a
label — but new archives file under the canonical name (the
derivation returns it), so those brands split across two folders
going forward unless the old folder is renamed. This module is that
rename, plan-first like ``labels merge`` and ``labels cleanup``:
without ``--apply`` it prints the plan and changes nothing; only
``--apply`` executes it.

The rename set is recomputed from the live labels and the disk on
every run — never from a stale CSV — by reusing
:func:`labels_verify.build_verify_report` and taking its
``normalized-only`` rows (same normalized name, different spelling).
A folder whose destination already exists as a genuinely different
directory is skipped, never merged: sender subdirs and filenames
could collide, and merging needs a human call. A case-only rename
(``GitHub`` -> ``Github``) is not a collision: on a case-insensitive
filesystem the destination "exists" but resolves to the source
itself, so it is allowed through. The target name is never
sanitized — the point is the folder name must EQUAL the label name —
so a label carrying a character Windows forbids in a directory name
is skipped as unrenamable on this OS instead.

Safety re-checks at apply time: the live labels are re-listed and
the drift set recomputed, and a folder is renamed only if it is
still in the normalized-only set with the same target spelling. A
folder whose label changed or vanished since the plan, a source
that is gone, or a destination that appeared in the meantime is
skipped with a note and the rest proceed; a failed rename reports
and the run continues, and the exit code is non-zero when anything
was skipped or failed. Each rename is one ``os.rename``, so it is
atomic and a re-run after a partial apply just picks up the
remainder.

Frontmatter is deliberately NOT rewritten here. Renaming the folder
binds the directory and stops new archives splitting the brand, but
the reports inside still carry the old spelling in their ``Brand``
field, and ``labels repair`` only fixes mangled Labels blocks — it
does not re-derive Brand. The plan therefore counts, per folder,
how many reports carry the old brand in frontmatter, so the size
of that follow-up is visible. After an apply, run
``gmail-toolkit index update``: the index stores report paths.
"""

from __future__ import annotations

import csv
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .labels_verify import build_verify_report
from .paths import iter_report_paths
from .services import GmailService

logger = logging.getLogger(__name__)

# Characters Windows forbids in a file or directory name. A label
# carrying one cannot become a folder name on the user's box, and
# the target is never sanitized — the folder must equal the label.
_ILLEGAL_WINDOWS_CHARS = frozenset('<>:"/\\|?*')

__all__ = [
    "RenameOp",
    "RenamePlan",
    "RenameResult",
    "apply_rename_plan",
    "build_rename_plan",
    "rename_plan_summary",
    "write_rename_plan_csv",
]


@dataclass(frozen=True)
class RenameOp:
    """Rename one brand folder to its live label's spelling."""

    directory: str
    label: str
    normalized_key: str
    # Reports under the folder (recursive ``*.md`` count).
    reports: int
    # Of those, how many carry the old folder name in frontmatter
    # ``Brand:`` — the size of the frontmatter re-derive follow-up.
    frontmatter_old_brand: int
    # True when the two spellings differ only by case (``GitHub`` ->
    # ``Github``): legal on a case-insensitive filesystem, not a
    # collision.
    case_only: bool


@dataclass
class RenamePlan:
    """The full rename plan, computed from the live labels and disk."""

    exports_dir: Path
    renames: list[RenameOp] = field(default_factory=list)
    # Folders left out of the plan, with the reason each was skipped.
    skipped: list[str] = field(default_factory=list)

    @property
    def report_count(self) -> int:
        """Reports sitting under the folders this plan renames."""
        return sum(op.reports for op in self.renames)


@dataclass
class RenameResult:
    """What an apply run did (and what it skipped or failed)."""

    renamed: int = 0
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _legal_directory_name(name: str) -> bool:
    """True when *name* can be a directory name on Windows.

    The target is never sanitized — the folder must equal the label
    — so an illegal name is a skip, not a rewrite. An empty or
    whitespace-only name is illegal too.
    """
    return bool(name.strip()) and not (set(name) & _ILLEGAL_WINDOWS_CHARS)


def _destination_state(source: Path, dest: Path) -> str:
    """How *dest* stands relative to *source*: free, same, occupied.

    ``free`` — nothing there, the rename can proceed. ``same`` —
    the destination resolves to the source itself, which is what a
    case-only rename looks like on a case-insensitive filesystem
    (``GitHub`` -> ``Github`` on NTFS): allowed, not a collision.
    ``occupied`` — a genuinely different directory already sits at
    the destination: skip, never merge. ``os.path.samefile`` is the
    check — it compares the underlying file, not the spelling — so
    it holds on both case-sensitive and case-insensitive filesystems.
    """
    if not dest.exists():
        return "free"
    try:
        same = os.path.samefile(source, dest)
    except OSError:
        same = False
    return "same" if same else "occupied"


def _read_brand(path: Path) -> str | None:
    """The ``Brand:`` frontmatter value of one report, or None.

    Mirrors the frontmatter extraction ``index_db._split_report``
    uses (a ``---`` block at the top of the file, YAML inside); a
    report that cannot be read or parsed has no brand for this
    count, never a failure.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("---\n"):
        return None
    closing = text.find("\n---\n", 4)
    if closing == -1:
        return None
    try:
        data = yaml.safe_load(text[4:closing])
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    brand = data.get("Brand")
    return str(brand) if brand is not None else None


def _folder_stats(source: Path, old_name: str) -> tuple[int, int]:
    """``(reports, frontmatter_old_brand)`` for one brand folder.

    Reports are the ``*.md`` files under the folder (the same walk
    the index uses, so extracted ``*.attachments`` files are not
    reports); the second number is how many of them still carry the
    old folder name in frontmatter ``Brand:``.
    """
    reports = 0
    old_brand = 0
    for path in iter_report_paths(source):
        reports += 1
        if _read_brand(path) == old_name:
            old_brand += 1
    return reports, old_brand


def _rename_dir(source: Path, dest: Path) -> None:
    """The rename itself: one ``os.rename``, atomic per folder.

    A separate function so a test can fault it for one folder
    without touching the filesystem.
    """
    os.rename(source, dest)


def build_rename_plan(service: GmailService, exports_dir: Path) -> RenamePlan:
    """Compute the folder-rename plan from the live labels and disk.

    The drift set is ``labels verify``'s ``normalized-only`` class:
    one folder and one live label under the same normalized key with
    different spellings. A folder whose live spelling is an illegal
    directory name, or whose destination is already occupied by a
    different directory, is left out of the renames and named in
    ``skipped`` with the reason. Raises ValueError when
    *exports_dir* is not a directory.
    """
    report = build_verify_report(service, exports_dir)
    plan = RenamePlan(exports_dir=exports_dir)
    for row in report.rows_of("normalized-only"):
        source = exports_dir / row.directory
        dest = exports_dir / row.label
        if not _legal_directory_name(row.label):
            note = (
                f"{row.directory!r} -> {row.label!r}: target is not a "
                "legal directory name on Windows, skipped"
            )
            logger.warning("Skipped rename: %s", note)
            plan.skipped.append(note)
            continue
        state = _destination_state(source, dest)
        if state == "occupied":
            note = (
                f"{row.directory!r} -> {row.label!r}: a different "
                f"directory already exists at {dest}, skipped — both "
                "folders left in place"
            )
            logger.warning("Skipped rename: %s", note)
            plan.skipped.append(note)
            continue
        reports, old_brand = _folder_stats(source, row.directory)
        plan.renames.append(
            RenameOp(
                directory=row.directory,
                label=row.label,
                normalized_key=row.normalized_key,
                reports=reports,
                frontmatter_old_brand=old_brand,
                case_only=row.directory.casefold() == row.label.casefold(),
            )
        )
    logger.info(
        "Folder rename plan: %d rename(s), %d skipped, %d report(s) "
        "under the renamed folders",
        len(plan.renames),
        len(plan.skipped),
        plan.report_count,
    )
    return plan


def rename_plan_summary(plan: RenamePlan) -> list[str]:
    """The plan as printable lines (no changes beyond the build)."""
    lines = [
        f"Folder rename plan (from the live label list + {plan.exports_dir}):",
        f"  {len(plan.renames)} folder(s) to rename to the live label "
        f"spelling, {plan.report_count:,} report(s) under them",
    ]
    if not plan.renames and not plan.skipped:
        return lines + ["  no name drift found."]
    for op in plan.renames:
        case = " (case-only)" if op.case_only else ""
        lines.append(
            f"  {op.directory} -> {op.label}{case}: "
            f"{op.reports:,} report(s), {op.frontmatter_old_brand:,} "
            "with the old brand in frontmatter"
        )
    if plan.skipped:
        lines.append(f"  {len(plan.skipped)} skipped:")
        for note in plan.skipped:
            lines.append(f"    {note}")
    lines.append(
        "Note: this renames folders only — the reports inside still "
        "carry the old spelling in their Brand frontmatter, and "
        "`labels repair` does not re-derive Brand. A frontmatter "
        "re-derive is a separate step."
    )
    return lines


def write_rename_plan_csv(plan: RenamePlan, path: Path) -> Path:
    """Write the plan to a CSV for review before an apply.

    One row per rename, in normalized-key order. Columns are
    ``directory``, ``label``, ``normalized_key``, ``reports``,
    ``frontmatter_old_brand`` — the last two show the weight of
    each rename and the size of the frontmatter follow-up. Skipped
    folders are not rows; they are named in the printed summary.
    The parent directory is created when needed. Returns the path
    written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(plan.renames, key=lambda op: op.normalized_key)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "directory",
                "label",
                "normalized_key",
                "reports",
                "frontmatter_old_brand",
            ],
        )
        writer.writeheader()
        for op in ordered:
            writer.writerow(
                {
                    "directory": op.directory,
                    "label": op.label,
                    "normalized_key": op.normalized_key,
                    "reports": op.reports,
                    "frontmatter_old_brand": op.frontmatter_old_brand,
                }
            )
    return path


def apply_rename_plan(service: GmailService, plan: RenamePlan) -> RenameResult:
    """Execute *plan* against the disk; return a summary.

    The live labels are re-listed and the drift set recomputed, and
    a folder is renamed only if it is still a normalized-only pair
    with the same target spelling: a label that changed or vanished
    since the plan is skipped, not renamed to a stale spelling. A
    source that is gone, or a destination that appeared in the
    meantime, is likewise skipped with a note. A single rename that
    fails (an OS error) is recorded and the run continues — one bad
    folder cannot abort the rest. Every rename logs its own line as
    it runs, so a long apply never sits silent.
    """
    result = RenameResult()
    fresh = build_rename_plan(service, plan.exports_dir)
    fresh_targets = {
        (op.directory, op.normalized_key): op.label for op in fresh.renames
    }
    for op in plan.renames:
        source = plan.exports_dir / op.directory
        dest = plan.exports_dir / op.label
        key = (op.directory, op.normalized_key)
        if not source.is_dir():
            note = f"{op.directory!r}: source folder is gone, skipped"
            logger.warning("Skipped rename: %s", note)
            result.skipped.append(note)
            continue
        state = _destination_state(source, dest)
        if state == "occupied":
            note = (
                f"{op.directory!r} -> {op.label!r}: a different "
                f"directory already exists at {dest}, skipped — both "
                "folders left in place"
            )
            logger.warning("Skipped rename: %s", note)
            result.skipped.append(note)
            continue
        if fresh_targets.get(key) != op.label:
            note = (
                f"{op.directory!r} -> {op.label!r}: no longer a "
                "name-drift pair against the live labels, skipped"
            )
            logger.warning("Skipped rename: %s", note)
            result.skipped.append(note)
            continue
        try:
            _rename_dir(source, dest)
        except OSError as exc:
            note = f"{op.directory!r} -> {op.label!r}: rename failed ({exc}), skipped"
            logger.warning("Failed rename: %s", note)
            result.failed.append(note)
            continue
        logger.info("Renamed folder %r -> %r", op.directory, op.label)
        result.renamed += 1
    return result
