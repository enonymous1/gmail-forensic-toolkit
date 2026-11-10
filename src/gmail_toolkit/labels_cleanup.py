"""Plan and apply the one-label-per-brand cleanup.

The brand-label review (``brand-label-review/``) classified every
label: 206 already one-per-brand (keep), 3,504 to remove (per-sender
and sub-labels), 1,385 brand labels to create. This module turns
those CSVs into a concrete plan and, on ``--apply``, executes it.

The plan minimises API calls. Gmail has no batch delete or batch
create for labels — one call per label — so the saving comes from
renames: a brand with exactly one label to remove and no brand label
yet is renamed to the brand name with one ``PATCH`` instead of a
delete plus a create, and its messages keep their filing (they keep
the label, just under its new name). That covers 831 of the 1,385
brands and preserves 41,103 messages.

The remaining question is the 213,763 messages under the labels
that are deleted outright. Deleting a label strips it from those
messages — they keep the mail but lose the brand filing. Moving
them to their brand label costs roughly 2,900 more calls (one
``messages.list`` per label to find its messages, plus
``batchModify`` in chunks of 1,000), so it is opt-in
(``--move-messages``). Without it, the brand labels only file new
mail (via the re-pointed filters) and the 41,103 renamed messages.

Order matters. Filters must be re-pointed to the brand labels
*before* this runs, or new mail re-creates the per-sender label
(Gmail creates a label when a filter applies it). Within the apply:
create/rename the brand labels first (so every brand has an ID),
then move messages (which needs the old label to still exist to
find its messages), then delete the old labels.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field
from pathlib import Path

from .gmail_api import (
    create_label,
    delete_label,
    list_labels,
    list_message_ids_by_label,
    modify_messages,
    patch_label,
)
from .services import GmailService
from .settings import DEFAULT_SETTINGS

# Gmail API limits (Settings defaults).
_LIST_PAGE_SIZE = DEFAULT_SETTINGS.gmail_page_size
_MODIFY_CHUNK_SIZE = DEFAULT_SETTINGS.batch_modify_chunk_size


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
    # Brand -> the name of its brand label that already exists (the
    # keep set). Deleted labels of these brands move their messages
    # to this label instead of a renamed or created one.
    keep_labels: dict[str, str] = field(default_factory=dict)
    messages_preserved: int = 0
    messages_to_move: int = 0

    @property
    def label_calls(self) -> int:
        """API calls for the label operations alone."""
        return len(self.renames) + len(self.deletes) + len(self.creates)

    @property
    def list_calls(self) -> int:
        """``messages.list`` calls to find messages, if moving them."""
        return sum(math.ceil(op.messages / _LIST_PAGE_SIZE) for op in self.deletes)

    @property
    def modify_calls(self) -> int:
        """``batchModify`` calls to move messages, if moving them.

        One call moves one label's messages (a call carries a single
        add/remove label pair), so this is the per-label sum, not one
        chunk over the total.
        """
        return sum(math.ceil(op.messages / _MODIFY_CHUNK_SIZE) for op in self.deletes)

    @property
    def total_calls_with_moves(self) -> int:
        """API calls for label ops plus message moves."""
        return self.label_calls + self.list_calls + self.modify_calls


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
    keep_path = review_dir / "labels-to-keep.csv"
    if not remove_path.is_file():
        raise FileNotFoundError(f"no such file: {remove_path}")
    if not create_path.is_file():
        raise FileNotFoundError(f"no such file: {create_path}")
    remove_rows = _read_csv(remove_path)
    create_brands = {row["brand"] for row in _read_csv(create_path)}
    keep_labels = (
        {row["brand"]: row["label"] for row in _read_csv(keep_path)}
        if keep_path.is_file()
        else {}
    )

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
    plan.keep_labels = keep_labels
    plan.messages_preserved = sum(op.messages for op in plan.renames)
    plan.messages_to_move = sum(op.messages for op in plan.deletes)
    return plan


def plan_summary(plan: CleanupPlan, *, move_messages: bool) -> list[str]:
    """The dry-run plan as printable lines (no API calls)."""
    lines = [
        "Label cleanup plan (from brand-label-review/):",
        f"  {len(plan.renames)} rename(s) — one per-sender label becomes "
        f"its brand name (1 PATCH each), preserving "
        f"{plan.messages_preserved:,} message(s)",
        f"  {len(plan.deletes)} delete(s) — the remaining per-sender "
        f"and sub-labels (1 DELETE each)",
        f"  {len(plan.creates)} create(s) — brand labels for brands "
        f"with more than one label to remove (1 POST each)",
    ]
    if plan.keep_labels:
        lines.append(
            f"  {len(plan.keep_labels)} brand label(s) already exist — "
            f"deleted labels of those brands move their messages to "
            f"the existing label"
        )
    lines.append(f"  label operations: {plan.label_calls} API call(s)")
    if move_messages:
        lines.extend(
            [
                f"  message moves: {plan.messages_to_move:,} message(s) "
                f"moved to their brand label",
                f"    {plan.list_calls} messages.list call(s) to find "
                f"them (one per label, 500/page)",
                f"    {plan.modify_calls} batchModify call(s) "
                f"(one per label, 1,000 messages each)",
                f"  total: {plan.total_calls_with_moves} API call(s)",
            ]
        )
    else:
        lines.extend(
            [
                f"  messages under the deleted labels: "
                f"{plan.messages_to_move:,} — they keep the mail but "
                f"lose the brand filing (no re-labeling)",
                f"  total: {plan.label_calls} API call(s) (labels only)",
                "  (add --move-messages to also move those messages "
                f"to their brand label: +{plan.list_calls + plan.modify_calls} "
                f"call(s), {plan.total_calls_with_moves} total)",
            ]
        )
    return lines


@dataclass
class CleanupResult:
    """What an apply run did (and what it skipped)."""

    renamed: int = 0
    deleted: int = 0
    created: int = 0
    messages_moved: int = 0
    skipped: list[str] = field(default_factory=list)


def apply_cleanup_plan(
    service: GmailService,
    plan: CleanupPlan,
    *,
    move_messages: bool,
) -> CleanupResult:
    """Execute *plan* against the live account; return a summary.

    Creates/renames the brand labels first, then (when
    *move_messages*) moves each deleted label's messages to its
    brand label, then deletes the old labels. A label named in the
    plan but absent from the live account is skipped with a note,
    not a failure — the review CSVs may be stale. A brand label
    that already exists is reused, not created twice.
    """
    result = CleanupResult()
    # One list call resolves every name to an ID.
    live = {
        str(item.get("name", "")): str(item.get("id", ""))
        for item in list_labels(service)
        if item.get("id")
    }
    brand_ids: dict[str, str] = {}
    # Brands that already have a brand label (the keep set) resolve
    # to that label's live ID.
    for brand, label_name in plan.keep_labels.items():
        label_id = live.get(label_name)
        if label_id is not None:
            brand_ids[brand] = label_id
    for rename in plan.renames:
        label_id = live.get(rename.old_name)
        if label_id is None:
            result.skipped.append(f"rename: label not found: {rename.old_name!r}")
            continue
        patch_label(service, label_id, rename.brand)
        brand_ids[rename.brand] = label_id
        result.renamed += 1
    for create in plan.creates:
        existing = live.get(create.brand)
        if existing is not None:
            brand_ids[create.brand] = existing
            result.created += 1
            continue
        brand_ids[create.brand] = create_label(service, create.brand)
        result.created += 1
    if move_messages:
        for delete in plan.deletes:
            label_id = live.get(delete.name)
            if label_id is None:
                result.skipped.append(f"move: label not found: {delete.name!r}")
                continue
            brand_id = brand_ids.get(delete.brand)
            if brand_id is None:
                result.skipped.append(f"move: no brand label for {delete.brand!r}")
                continue
            message_ids = list_message_ids_by_label(service, label_id)
            if not message_ids:
                continue
            result.messages_moved += modify_messages(
                service,
                message_ids,
                add_label_ids=[brand_id],
                remove_label_ids=[label_id],
            )
    for delete in plan.deletes:
        label_id = live.get(delete.name)
        if label_id is None:
            if not move_messages:
                result.skipped.append(f"delete: label not found: {delete.name!r}")
            continue
        delete_label(service, label_id)
        result.deleted += 1
    return result
