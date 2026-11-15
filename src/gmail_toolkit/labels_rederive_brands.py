"""Re-derive the frontmatter Brand in reports: ``labels rederive-brands``.

``labels rename-folders`` (2.63.0) renamed 55 brand folders to their
canonical live spellings, but the reports inside still carry the old
squashed spelling in their frontmatter ``Brand:`` field, so the
viewer still shows both spellings as separate brands. This command
fixes the files: for each report under ``--exports-dir``, the
frontmatter ``Brand:`` must equal its enclosing brand folder's
name, and where it differs only that line is rewritten, preserving
everything else byte-for-byte.

Three things this is NOT, so they are never confused:

- ``labels repair`` only fixes mangled ``Labels`` blocks (labels
  split naively on commas). It does not re-derive Brand.
- The index-level ``_rederive_brands`` in ``index_db`` re-derives
  brand on index rows only. It does not touch the report files.
- This command rewrites the ``Brand:`` line in the report files
  themselves. It makes no Gmail calls at all — local only.

The parse and the rewrite reuse the helpers ``labels repair``
uses: :func:`index_db._split_report` for the frontmatter parse and
:func:`index_db._replace_brand_line` for the single-line rewrite
(the sibling of ``_replace_labels_block``), so there is no second
frontmatter parser. A report that cannot be read or parsed, or has
no ``Brand:`` key, is skipped, never fatal. Reports under
``Individual/<sender>/`` already carry Brand ``Individual`` ==
folder name, so they are no-ops. ``.eml`` / ``.html`` / ``.json``
siblings are never touched — only ``*.md`` reports (the same walk
the index uses).

Plan-first, following ``labels merge`` / ``labels rename-folders``:
without ``--apply`` the plan prints grouped by folder (old brand
-> folder name, report count per folder) and nothing changes;
``--plan-output <csv>`` writes every folder row (``folder``,
``old_brand``, ``new_brand``, ``reports``); only ``--apply``
executes. The plan is the safety net for scope: it lists every
Brand/folder mismatch it finds, not just the 55 renamed folders —
if it shows unexpected folders, review them before applying. A
per-file failure is recorded and the run continues; the exit code
is non-zero when anything failed. After an apply, run
``gmail-toolkit index update``: the index stores brand from
frontmatter.
"""

from __future__ import annotations

import contextlib
import csv
import logging
from dataclasses import dataclass, field
from pathlib import Path

from .index_db import _replace_brand_line, _split_report
from .labels_verify import NON_BRAND_DIRS
from .paths import iter_report_paths, write_text_atomic

logger = logging.getLogger(__name__)

__all__ = [
    "RederiveBrandsPlan",
    "RederiveBrandsResult",
    "RederiveFolderOp",
    "apply_rederive_plan",
    "build_rederive_plan",
    "rederive_plan_summary",
    "write_rederive_plan_csv",
]


@dataclass(frozen=True)
class RederiveFolderOp:
    """One folder's Brand mismatch: its reports carry *old_brand*."""

    folder: str
    old_brand: str
    # The folder name — the Brand every report under it must carry.
    new_brand: str
    # Reports under the folder carrying *old_brand* in frontmatter.
    reports: int


@dataclass
class RederiveBrandsPlan:
    """The full re-derive plan, computed from the disk."""

    exports_dir: Path
    folders: list[RederiveFolderOp] = field(default_factory=list)
    # Reports already carrying their folder's name (no change).
    matching: int = 0
    # Reports skipped: unreadable, unparseable, or no Brand key.
    skipped: int = 0
    # Reports counted, per (folder, old brand) — the apply's file
    # list, in walk order. Kept out of the CSV (one row per folder).
    files: dict[tuple[str, str], list[Path]] = field(default_factory=dict)

    @property
    def report_count(self) -> int:
        """Reports the plan will rewrite."""
        return sum(op.reports for op in self.folders)


@dataclass
class RederiveBrandsResult:
    """What an apply run did (and what it skipped or failed)."""

    changed: int = 0
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _read_brand(path: Path) -> str | None:
    """The ``Brand:`` frontmatter value of one report, or None.

    None covers every non-answer the same way: the file cannot be
    read, has no frontmatter, the frontmatter does not parse, or
    there is no ``Brand:`` key. A report with no brand is skipped
    by the caller, never treated as a mismatch.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    frontmatter, _body, _tracking = _split_report(text)
    brand = frontmatter.get("Brand")
    return str(brand) if brand is not None else None


def build_rederive_plan(exports_dir: Path) -> RederiveBrandsPlan:
    """Compute the Brand re-derive plan for *exports_dir*.

    Every top-level directory except the reserved non-brand ones
    (``labels/``, ``deals/``, ``filters/``, ``calendar/`` — the
    same exclusion ``labels verify`` uses) is a brand folder, and
    every ``*.md`` report under it must carry that folder's name
    as its frontmatter Brand. Reports are grouped by (folder, old
    brand), so one folder with two different stale spellings gets
    two rows. Raises ValueError when *exports_dir* is not a
    directory.
    """
    if not exports_dir.is_dir():
        raise ValueError(f"no such exports directory: {exports_dir}")
    plan = RederiveBrandsPlan(exports_dir=exports_dir)
    grouped: dict[tuple[str, str], list[Path]] = {}
    for folder in sorted(
        entry
        for entry in exports_dir.iterdir()
        if entry.is_dir() and entry.name not in NON_BRAND_DIRS
    ):
        for path in iter_report_paths(folder):
            brand = _read_brand(path)
            if brand is None:
                plan.skipped += 1
                continue
            if brand == folder.name:
                plan.matching += 1
                continue
            grouped.setdefault((folder.name, brand), []).append(path)
    plan.files = grouped
    plan.folders = [
        RederiveFolderOp(
            folder=folder,
            old_brand=old,
            new_brand=folder,
            reports=len(paths),
        )
        for (folder, old), paths in sorted(grouped.items())
    ]
    logger.info(
        "Brand re-derive plan: %d folder(s), %d report(s) to rewrite, "
        "%d already matching, %d skipped",
        len(plan.folders),
        plan.report_count,
        plan.matching,
        plan.skipped,
    )
    return plan


def rederive_plan_summary(plan: RederiveBrandsPlan) -> list[str]:
    """The plan as printable lines (no changes beyond the build)."""
    lines = [
        f"Brand re-derive plan (from the reports under {plan.exports_dir}):",
        f"  {len(plan.folders)} folder(s) with a Brand/folder mismatch, "
        f"{plan.report_count:,} report(s) to rewrite, "
        f"{plan.matching:,} already matching, {plan.skipped:,} skipped",
    ]
    if not plan.folders:
        return lines + ["  every report's Brand already matches its folder."]
    for op in plan.folders:
        lines.append(
            f"  {op.folder}: {op.old_brand!r} -> {op.new_brand!r}: "
            f"{op.reports:,} report(s)"
        )
    lines.append(
        "Note: this rewrites only the Brand line in each report's "
        "frontmatter. `labels repair` fixes mangled Labels blocks "
        "only, and the index-level _rederive_brands fixes index rows "
        "only — neither touches the files. After an apply, run "
        "`gmail-toolkit index update`: the index stores brand from "
        "frontmatter."
    )
    return lines


def write_rederive_plan_csv(plan: RederiveBrandsPlan, path: Path) -> Path:
    """Write the plan to a CSV for review before an apply.

    One row per (folder, old brand) group, in folder order. Columns
    are ``folder``, ``old_brand``, ``new_brand``, ``reports``. The
    parent directory is created when needed. Returns the path
    written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["folder", "old_brand", "new_brand", "reports"],
        )
        writer.writeheader()
        for op in plan.folders:
            writer.writerow(
                {
                    "folder": op.folder,
                    "old_brand": op.old_brand,
                    "new_brand": op.new_brand,
                    "reports": op.reports,
                }
            )
    return path


def _rederive_one(path: Path, folder: str, old_brand: str) -> str:
    """Rewrite one report's Brand line; return "changed"/"skipped"/"failed".

    The report is re-read and re-parsed first: a file whose Brand
    already equals the folder (changed since the plan) or whose
    Brand is no longer the planned old spelling is skipped, not
    rewritten to a stale expectation. Only the ``Brand:`` line
    changes — the rest of the file is preserved byte-for-byte —
    and the rewrite is verified by re-parsing; a failed write or
    verification restores the original text and reports "failed".
    This never raises: a single bad report must not kill the run.
    """
    try:
        original = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "failed"
    frontmatter, _body, _tracking = _split_report(original)
    brand = frontmatter.get("Brand")
    if brand is None:
        return "skipped"
    if str(brand) == folder:
        return "skipped"
    if str(brand) != old_brand:
        return "skipped"
    if not original.startswith("---\n"):
        return "failed"
    closing = original.find("\n---\n", 4)
    if closing == -1:
        return "failed"
    new_frontmatter = _replace_brand_line(original[4:closing], folder)
    if new_frontmatter is None:
        return "failed"
    new_text = original[:4] + new_frontmatter + original[closing:]
    try:
        write_text_atomic(path, new_text)
        check = _read_brand(path)
    except (OSError, UnicodeDecodeError):
        with contextlib.suppress(OSError):
            write_text_atomic(path, original)
        return "failed"
    if check != folder:
        with contextlib.suppress(OSError):
            write_text_atomic(path, original)
        return "failed"
    return "changed"


def apply_rederive_plan(plan: RederiveBrandsPlan) -> RederiveBrandsResult:
    """Execute *plan* against the disk; return a summary.

    Each planned file is re-checked before it is rewritten (see
    :func:`_rederive_one`), and a single file that fails is
    recorded and the run continues — one bad report cannot abort
    the rest. Every change logs its own line as it runs, so a long
    apply never sits silent.
    """
    result = RederiveBrandsResult()
    for op in plan.folders:
        for path in plan.files.get((op.folder, op.old_brand), []):
            rel = path.relative_to(plan.exports_dir).as_posix()
            outcome = _rederive_one(path, op.folder, op.old_brand)
            if outcome == "changed":
                logger.info("Re-derived Brand in %r -> %r", rel, op.folder)
                result.changed += 1
            elif outcome == "skipped":
                note = f"{rel}: Brand no longer {op.old_brand!r}, skipped"
                logger.warning("Skipped re-derive: %s", note)
                result.skipped.append(note)
            else:
                note = f"{rel}: rewrite failed"
                logger.warning("Failed re-derive: %s", note)
                result.failed.append(note)
    return result
