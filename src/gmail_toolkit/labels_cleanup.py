"""Plan and apply the one-label-per-brand cleanup.

The brand-label review (``brand-label-review/``) classified every
label: 206 already one-per-brand (keep), 3,504 to remove (per-sender
and sub-labels), 1,385 brand labels to create. This module turns
those CSVs into a concrete plan and applies it. It deals only with
labels — creating, renaming, and deleting them. Moving messages
between labels is a separate concern and lives in the messages
module, not here.

The plan minimises API calls. Gmail has no batch delete or batch
create for labels — one call per label — so the saving comes from
renames: a brand with exactly one label to remove and no brand label
yet is renamed to the brand name with one ``PATCH`` instead of a
delete plus a create, and its messages keep their filing (they keep
the label, just under its new name). That covers 831 of the 1,385
brands and preserves 41,103 messages.

Deleting a label strips it from the messages under it — they keep
the mail but lose the brand filing. The dry run reports how many
messages that is (213,763 on the real CSVs), so the cost is visible
before anything runs; re-filing those messages is the messages
module's job.

Order matters. Filters must be re-pointed to the brand labels
*before* this runs, or new mail re-creates the per-sender label
(Gmail creates a label when a filter applies it).
"""

from __future__ import annotations

import csv
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from googleapiclient.errors import HttpError

from .gmail_api import create_label, delete_label, list_labels, patch_label
from .services import GmailService

logger = logging.getLogger(__name__)

# A per-label failure with one of these statuses is about that
# label, not the run: Gmail can refuse a single label (observed
# 2026-11-11: labels.delete on a plain user label returned HTTP
# 400 failedPrecondition with no filter referencing it) and
# retrying the same call cannot fix it. Skip it with a note and
# keep going; anything else (a 5xx, a network error, a 429 that
# exhausted its retries) still aborts the run, because that is
# about the environment, and re-running cleanly is the recovery.
_SKIPPABLE_HTTP_STATUSES = frozenset({400, 404})


def _skippable_status(exc: HttpError) -> int | None:
    """HTTP status when *exc* is a skippable per-label failure, else None."""
    status = getattr(exc.resp, "status", None)
    return status if status in _SKIPPABLE_HTTP_STATUSES else None


@dataclass(frozen=True)
class RenameOp:
    """Rename one per-sender label to its brand name (1 PATCH)."""

    brand: str
    old_name: str
    messages: int


@dataclass(frozen=True)
class DeleteOp:
    """Delete one per-sender/sub-label (1 DELETE)."""

    brand: str
    name: str
    messages: int


@dataclass(frozen=True)
class CreateOp:
    """Create one brand label (1 POST)."""

    brand: str


@dataclass
class CleanupPlan:
    """The full cleanup plan, computed from the review CSVs."""

    renames: list[RenameOp] = field(default_factory=list)
    deletes: list[DeleteOp] = field(default_factory=list)
    creates: list[CreateOp] = field(default_factory=list)
    messages_preserved: int = 0
    # Messages under the labels being deleted. They keep the mail
    # but lose the brand filing; re-filing them is the messages
    # module's job, not this one.
    messages_under_deleted: int = 0

    @property
    def label_calls(self) -> int:
        """API calls for the label operations."""
        return len(self.renames) + len(self.deletes) + len(self.creates)


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def build_cleanup_plan(review_dir: Path) -> CleanupPlan:
    """Compute the cleanup plan from the review CSVs in *review_dir*.

    Reads ``labels-to-remove.csv`` (brand, label, messages) and
    ``labels-to-create.csv`` (brand). A brand with exactly one label
    to remove and a brand label to create becomes a rename; the rest
    are deletes plus fresh creates. Raises ``FileNotFoundError`` when
    a CSV is missing, so the caller can report it plainly.
    """
    remove_path = review_dir / "labels-to-remove.csv"
    create_path = review_dir / "labels-to-create.csv"
    if not remove_path.is_file():
        raise FileNotFoundError(f"no such file: {remove_path}")
    if not create_path.is_file():
        raise FileNotFoundError(f"no such file: {create_path}")
    remove_rows = _read_csv(remove_path)
    create_brands = {row["brand"] for row in _read_csv(create_path)}

    by_brand: dict[str, list[dict[str, str]]] = {}
    for row in remove_rows:
        by_brand.setdefault(row["brand"], []).append(row)

    plan = CleanupPlan()
    for brand, rows in sorted(by_brand.items()):
        if len(rows) == 1 and brand in create_brands:
            row = rows[0]
            plan.renames.append(
                RenameOp(
                    brand=brand,
                    old_name=row["label"],
                    messages=int(row["messages"]),
                )
            )
        else:
            for row in rows:
                plan.deletes.append(
                    DeleteOp(
                        brand=brand,
                        name=row["label"],
                        messages=int(row["messages"]),
                    )
                )
    renamed_brands = {op.brand for op in plan.renames}
    for brand in sorted(create_brands - renamed_brands):
        plan.creates.append(CreateOp(brand=brand))
    plan.messages_preserved = sum(op.messages for op in plan.renames)
    plan.messages_under_deleted = sum(op.messages for op in plan.deletes)
    return plan


def write_plan_csv(
    plan: CleanupPlan, path: Path, *, renames_only: bool = False
) -> Path:
    """Write the plan to a CSV for review before an apply.

    One row per operation, in the order the plan runs them: renames,
    then deletes, then creates. Columns are ``operation``, ``brand``,
    ``old_label``, ``new_label``, ``messages`` — a rename's
    ``new_label`` is the brand name, a delete's ``new_label`` is
    empty, a create's ``old_label`` and ``messages`` are empty. With
    ``renames_only`` set, only the rename rows are written. The
    parent directory is created when needed. Returns the path
    written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["operation", "brand", "old_label", "new_label", "messages"],
        )
        writer.writeheader()
        for rename in plan.renames:
            writer.writerow(
                {
                    "operation": "rename",
                    "brand": rename.brand,
                    "old_label": rename.old_name,
                    "new_label": rename.brand,
                    "messages": rename.messages,
                }
            )
        if renames_only:
            return path
        for delete in plan.deletes:
            writer.writerow(
                {
                    "operation": "delete",
                    "brand": delete.brand,
                    "old_label": delete.name,
                    "new_label": "",
                    "messages": delete.messages,
                }
            )
        for create in plan.creates:
            writer.writerow(
                {
                    "operation": "create",
                    "brand": create.brand,
                    "old_label": "",
                    "new_label": create.brand,
                    "messages": "",
                }
            )
    return path


def plan_summary(plan: CleanupPlan, *, renames_only: bool = False) -> list[str]:
    """The dry-run plan as printable lines (no API calls).

    With ``renames_only`` set, only the rename leg is shown — the
    deletes and creates are omitted, along with the message count
    under the deleted labels.
    """
    rename_lines = [
        "Label cleanup plan (from brand-label-review/):",
        f"  {len(plan.renames)} rename(s) — one per-sender label becomes "
        f"its brand name (1 PATCH each), preserving "
        f"{plan.messages_preserved:,} message(s)",
    ]
    if renames_only:
        return rename_lines + [
            f"  label operations: {len(plan.renames)} API call(s)",
        ]
    return rename_lines + [
        f"  {len(plan.deletes)} delete(s) — the remaining per-sender "
        f"and sub-labels (1 DELETE each)",
        f"  {len(plan.creates)} create(s) — brand labels for brands "
        f"with more than one label to remove (1 POST each)",
        f"  label operations: {plan.label_calls} API call(s)",
        f"  messages under the deleted labels: "
        f"{plan.messages_under_deleted:,} — they keep the mail but "
        f"lose the brand filing (re-filing them is the messages "
        f"module's job)",
        f"  total: {plan.label_calls} API call(s)",
    ]


@dataclass
class CleanupResult:
    """What an apply run did (and what it skipped)."""

    renamed: int = 0
    deleted: int = 0
    created: int = 0
    skipped: list[str] = field(default_factory=list)


def apply_cleanup_plan(
    service: GmailService,
    plan: CleanupPlan,
    *,
    renames_only: bool = False,
) -> CleanupResult:
    """Execute *plan* against the live account; return a summary.

    Creates/renames the brand labels first, then deletes the old
    labels. A label named in the plan but absent from the live
    account is skipped with a note, not a failure — the review CSVs
    may be stale. A brand label that already exists is reused, not
    created twice. A single label call that fails with HTTP 400 or
    404 is likewise skipped with a note and the run continues: one
    label Gmail refuses cannot be allowed to abort the other four
    thousand. Anything else still aborts the run.

    With ``renames_only`` set, only the renames run — no creates,
    no deletes — so the least-damaging leg can go first on its own.
    """
    result = CleanupResult()
    # One list call resolves every name to an ID.
    live = {
        str(item.get("name", "")): str(item.get("id", ""))
        for item in list_labels(service)
        if item.get("id")
    }
    for rename in plan.renames:
        label_id = live.get(rename.old_name)
        if label_id is None:
            logger.warning("Skipped rename: label not found: %r", rename.old_name)
            result.skipped.append(f"rename: label not found: {rename.old_name!r}")
            continue
        started = time.monotonic()
        try:
            patch_label(service, label_id, rename.brand)
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            logger.warning("Skipped rename: HTTP %s: %r", status, rename.old_name)
            result.skipped.append(f"rename: HTTP {status}: {rename.old_name!r}")
            continue
        logger.info(
            "Renamed %r -> %r (%.2fs)",
            rename.old_name,
            rename.brand,
            time.monotonic() - started,
        )
        result.renamed += 1
    if renames_only:
        return result
    for create in plan.creates:
        if create.brand in live:
            logger.info("Brand label %r already exists, reused", create.brand)
            result.created += 1
            continue
        started = time.monotonic()
        try:
            create_label(service, create.brand)
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            logger.warning("Skipped create: HTTP %s: %r", status, create.brand)
            result.skipped.append(f"create: HTTP {status}: {create.brand!r}")
            continue
        logger.info(
            "Created label %r (%.2fs)", create.brand, time.monotonic() - started
        )
        result.created += 1
    for delete in plan.deletes:
        label_id = live.get(delete.name)
        if label_id is None:
            logger.warning("Skipped delete: label not found: %r", delete.name)
            result.skipped.append(f"delete: label not found: {delete.name!r}")
            continue
        started = time.monotonic()
        try:
            delete_label(service, label_id)
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            logger.warning("Skipped delete: HTTP %s: %r", status, delete.name)
            result.skipped.append(f"delete: HTTP {status}: {delete.name!r}")
            continue
        logger.info("Deleted label %r (%.2fs)", delete.name, time.monotonic() - started)
        result.deleted += 1
    return result
