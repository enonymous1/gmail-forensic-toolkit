"""Check the live Gmail labels stay bound to the export brand folders.

The archive files reports under ``exports/<Brand>/<Sender>/`` and the
live account carries one label per brand, but nothing enforced that
the two sides agree: a label deleted live (the 2.43.0 cleanup removed
2,673 of them) leaves an orphaned brand folder, a label created by a
relabel or a filter for a sender with no archived reports has no
folder, and a folder can still carry the pre-merge spelling
(``Homedepot``) while the live label is now ``Home Depot``. This
module binds the two sides on existence and names only, read-only:
one ``labels.list`` call (1 quota unit) plus a scan of the
top-level directories under ``--exports-dir``.

Matching reuses :func:`gmail_api._normalize_label_name` — the exact
key ``labels_merge`` uses (casefolded, separators stripped), so a
folder and a label that Gmail would treat as the same name match
here too. Four classes plus collisions: an exact match (folder name
== label name), a normalized-only match (same key, different
spelling — name drift), a folder with no live label, a live label
with no folder, and a collision — one normalized key with more than
one folder or more than one label, where every member is listed.

Excluded, and counted in the summary so the filtering is visible:
system labels (``type == "system"``), ``CATEGORY_*`` labels, and
nested labels (names containing ``/``, e.g. ``INBOX/By Sender/*``),
which cannot be brand folders by construction. ``Individual`` is a
brand folder (the fallback brand in ``branding``) and is checked
like any other. The reserved top-level folders under the exports
dir — ``labels/``, ``deals/``, ``filters/``, ``calendar/`` — are not
brands and are left out; top-level files (``index.db``, ``tags.db``)
are ignored because only directories are scanned.

Deliberately out of scope for v1: comparing per-folder report
counts against label message counts. The details file is a
point-in-time snapshot, so counts drift legitimately after any
archive run; v1 binds on existence and names only.
"""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gmail_api import _normalize_label_name, list_labels
from .services import GmailService

logger = logging.getLogger(__name__)

# Top-level folders under the exports dir that are not brand folders:
# the label/deal aggregates (pre-migration trees still carry them
# under exports/) and the filters/calendar exports. Everything else
# that is a directory is a brand folder.
NON_BRAND_DIRS = frozenset({"labels", "deals", "filters", "calendar"})

# Row classes, in the order the plan CSV lists them.
CLASS_ORDER = (
    "exact",
    "normalized-only",
    "collision",
    "directory-no-label",
    "label-no-directory",
)

# How many label-no-directory rows the printed summary shows before
# pointing at --plan-output for the rest.
_PRINTED_LABEL_NO_DIR_LIMIT = 20


@dataclass(frozen=True)
class VerifyRow:
    """One binding row: a folder, a label, or both, under one key."""

    kind: str
    directory: str = ""
    label: str = ""
    normalized_key: str = ""


@dataclass
class VerifyReport:
    """The full verify result: every row plus the exclusion counts."""

    exports_dir: Path
    rows: list[VerifyRow] = field(default_factory=list)
    directory_count: int = 0
    label_count: int = 0
    excluded_system: int = 0
    excluded_category: int = 0
    excluded_nested: int = 0

    def rows_of(self, kind: str) -> list[VerifyRow]:
        """Rows of one class, in normalized-key order."""
        return [row for row in self.rows if row.kind == kind]


def _kept_labels(labels: list[dict[str, Any]]) -> tuple[list[str], dict[str, int]]:
    """Filter the live list to candidate brand labels.

    Returns the kept label names plus the exclusion counts
    (``system``, ``category``, ``nested``), disjoint: a ``CATEGORY_*``
    name counts as category even though its type is ``system``, and a
    nested name counts as nested whatever its type.
    """
    kept: list[str] = []
    excluded = {"system": 0, "category": 0, "nested": 0}
    for label in labels:
        name = str(label.get("name", ""))
        if "/" in name:
            excluded["nested"] += 1
        elif name.startswith("CATEGORY_"):
            excluded["category"] += 1
        elif str(label.get("type", "user")) == "system":
            excluded["system"] += 1
        else:
            kept.append(name)
    return kept, excluded


def build_verify_report(service: GmailService, exports_dir: Path) -> VerifyReport:
    """Build the binding report for *exports_dir* against the live labels.

    Raises ValueError when *exports_dir* is not a directory — the
    caller turns that into a usage error, since a missing exports
    dir is almost always a wrong ``--exports-dir``.
    """
    if not exports_dir.is_dir():
        raise ValueError(f"no such exports directory: {exports_dir}")
    directories = sorted(
        entry.name
        for entry in exports_dir.iterdir()
        if entry.is_dir() and entry.name not in NON_BRAND_DIRS
    )
    labels, excluded = _kept_labels(list_labels(service))

    dirs_by_key: dict[str, list[str]] = {}
    for name in directories:
        dirs_by_key.setdefault(_normalize_label_name(name), []).append(name)
    labels_by_key: dict[str, list[str]] = {}
    for name in labels:
        labels_by_key.setdefault(_normalize_label_name(name), []).append(name)

    rows: list[VerifyRow] = []
    for key in sorted(set(dirs_by_key) | set(labels_by_key)):
        dirs = sorted(dirs_by_key.get(key, []))
        names = sorted(labels_by_key.get(key, []))
        if len(dirs) == 1 and len(names) == 1:
            kind = "exact" if dirs[0] == names[0] else "normalized-only"
            rows.append(VerifyRow(kind, dirs[0], names[0], key))
        elif len(dirs) == 1 and not names:
            rows.append(VerifyRow("directory-no-label", dirs[0], "", key))
        elif not dirs and len(names) == 1:
            rows.append(VerifyRow("label-no-directory", "", names[0], key))
        else:
            # Collision: more than one folder or more than one label
            # under one key — list every member, one row each.
            for directory in dirs:
                rows.append(
                    VerifyRow(
                        "collision",
                        directory,
                        names[0] if len(names) == 1 else "",
                        key,
                    )
                )
            for name in names:
                rows.append(
                    VerifyRow(
                        "collision",
                        dirs[0] if len(dirs) == 1 else "",
                        name,
                        key,
                    )
                )
    report = VerifyReport(
        exports_dir=exports_dir,
        rows=rows,
        directory_count=len(directories),
        label_count=len(labels),
        excluded_system=excluded["system"],
        excluded_category=excluded["category"],
        excluded_nested=excluded["nested"],
    )
    logger.info(
        "Label verify: %d directories, %d live labels kept "
        "(%d system, %d category, %d nested excluded); "
        "%d exact, %d normalized-only, %d collision, "
        "%d directory-no-label, %d label-no-directory",
        report.directory_count,
        report.label_count,
        report.excluded_system,
        report.excluded_category,
        report.excluded_nested,
        len(report.rows_of("exact")),
        len(report.rows_of("normalized-only")),
        len(report.rows_of("collision")),
        len(report.rows_of("directory-no-label")),
        len(report.rows_of("label-no-directory")),
    )
    return report


def verify_summary(report: VerifyReport) -> list[str]:
    """Printable summary lines for *report*.

    Counts per class plus the exclusion counts, every normalized-only,
    collision, and directory-no-label row, and the first 20
    label-no-directory rows with a pointer at ``--plan-output`` for
    the rest. Exact matches are counted, not listed.
    """
    lines = [
        f"Verified {report.directory_count} brand director(ies) in "
        f"{report.exports_dir} against {report.label_count} live label(s).",
        f"  {len(report.rows_of('exact'))} exact match(es)",
        f"  {len(report.rows_of('normalized-only'))} name drift "
        "(normalized-only match(es))",
        f"  {len(report.rows_of('collision'))} collision row(s)",
        f"  {len(report.rows_of('directory-no-label'))} director(ies) "
        "with no live label",
        f"  {len(report.rows_of('label-no-directory'))} live label(s) "
        "with no directory",
        "Excluded from the live side: "
        f"{report.excluded_system} system, "
        f"{report.excluded_category} category, "
        f"{report.excluded_nested} nested "
        "(names containing '/').",
    ]
    drift = report.rows_of("normalized-only")
    if drift:
        lines.append("\nName drift (directory -> live label):")
        lines.extend(f"  {row.directory} -> {row.label}" for row in drift)
    collisions = report.rows_of("collision")
    if collisions:
        lines.append("\nCollision(s) — one key, several members:")
        for row in collisions:
            left = row.directory or "(no directory)"
            right = row.label or "(no label)"
            lines.append(f"  [{row.normalized_key}] {left} | {right}")
    orphan_dirs = report.rows_of("directory-no-label")
    if orphan_dirs:
        lines.append("\nDirectories with no live label:")
        lines.extend(f"  {row.directory}" for row in orphan_dirs)
    orphan_labels = report.rows_of("label-no-directory")
    if orphan_labels:
        lines.append("\nLive labels with no directory:")
        shown = orphan_labels[:_PRINTED_LABEL_NO_DIR_LIMIT]
        lines.extend(f"  {row.label}" for row in shown)
        if len(orphan_labels) > _PRINTED_LABEL_NO_DIR_LIMIT:
            lines.append(
                f"  ... and {len(orphan_labels) - _PRINTED_LABEL_NO_DIR_LIMIT} "
                "more — use --plan-output for the full list"
            )
    if not drift and not collisions and not orphan_dirs and not orphan_labels:
        lines.append("\nAll labels bound — no drift.")
    return lines


def write_verify_plan_csv(report: VerifyReport, path: Path) -> Path:
    """Write every row to a CSV for review; return the path written.

    Columns are ``class``, ``directory``, ``label``,
    ``normalized_key``; rows are grouped by class (exact first) and
    sorted by normalized key within a class. The parent directory is
    created when needed.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    order = {kind: index for index, kind in enumerate(CLASS_ORDER)}
    ordered = sorted(
        report.rows,
        key=lambda row: (
            order[row.kind],
            row.normalized_key,
            row.directory,
            row.label,
        ),
    )
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["class", "directory", "label", "normalized_key"],
        )
        writer.writeheader()
        for row in ordered:
            writer.writerow(
                {
                    "class": row.kind,
                    "directory": row.directory,
                    "label": row.label,
                    "normalized_key": row.normalized_key,
                }
            )
    return path
