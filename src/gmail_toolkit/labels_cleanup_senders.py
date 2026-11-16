"""Clean up sender-string labels: ``labels cleanup-senders``.

The live account still carries 40 labels whose name is a sender's
full From header — a quoted display name followed by an
angle-bracketed address, e.g. ``"Sweet, Becky" <BSweet@novec.com>``
or ``Games/"Blizzard Entertainment, Inc" <noreply@em.blizzard.com>``.
They predate the toolkit's relabel, which only ever used brand
names, so they sit outside the one-label-per-brand structure.

The cleanup re-derives each message's place instead of restoring
the old structure: for every message under an oddball label, the
sender is fetched (never trusted from the address embedded in the
label name — a label can hold messages from other senders) and the
brand is derived with the same ``branding.resolve_brand`` path the
relabel uses, including the canonical pins. The messages move onto
their brand label with ``batchModify`` (1,000 per call), the brand
label is created only when no normalized match exists live, and
the oddball is deleted once it is empty. The deleted topic parents
(``Billing``, ``Games``, ...) are never restored — they are
irrelevant once each message is filed under its own brand — and
there is no rename op: a sender label has no brand spelling to
rename to.

Detection is the quoted form: a double-quoted display name
followed by ``<address>``. The loose "contains ``<...@...>``" rule
alone is NOT enough — on the real account it also matches 64
unquoted sender labels (``Mary <henriettar88@gmail.com>``,
``Billing/Auto Savers <autosaverstowing@gmail.com>``), which are a
different population and are left alone. The quoted rule yields
exactly the 40. An unquoted sender label is never an oddball here;
taking the unquoted population too is a designed extension point
(a broader detection rule), not this command.

The normalized lookup is load-bearing, not cosmetic: derivation
yields the squashed spelling (``Trendsource``), but the live label
is the merge's survivor (``TrendSource``). An exact-match lookup
would create a second ``Trendsource`` label and re-split a merged
pair, so targets resolve by the merge's normalized key (casefolded,
separators stripped) against the live list, and a label is created
only when no normalized match exists. System labels are never
targets: a brand that normalized-matches a system label is skipped
with a note, since a user label cannot take that name.

Plan-first, following ``labels merge`` / ``labels rename-folders``:
without ``--apply`` the plan prints and nothing changes;
``--plan-output <csv>`` writes every row (``label``,
``target_brand``, ``target_label``, ``target_is_new``,
``target_has_folder``, ``messages``) — one row per
(oddball, target brand), so a split across brands is visible
before anything moves; only ``--apply`` executes. ``--brands``
takes a brands JSON file the way the relabel's does (built-in
defaults when omitted or missing); ``--exports-dir`` is where
``target_has_folder`` is checked. Counts are exact: the plan lists
the messages under each oddball and fetches each sender, so no
details file is involved.

Apply-time re-checks (a stale plan must not act wrongly): the live
labels are re-listed and the derivation recomputed, and an oddball
is acted on only if it is still present with the same derivation
(the same (oddball, brand) groups over the same message sets). Each
brand label is created at most once per run, and only when its
normalized lookup still misses. After a label's groups have moved,
it is re-checked empty (one ``labels.get``) before it is deleted;
a label that still holds messages is NOT deleted. A per-label
failure is skipped with a note and the run continues; the exit
code is non-zero when anything was skipped or failed.

No folder changes. No index changes. No other Gmail writes.
"""

from __future__ import annotations

import csv
import logging
import math
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import typer
from googleapiclient.errors import HttpError

from .branding import load_brands, resolve_brand_from_map
from .gmail_api import (
    _normalize_label_name,
    batch_get_message_metadata,
    create_label,
    delete_label,
    get_label,
    list_labels,
    list_message_ids,
    modify_messages,
)
from .process_email import headers_dict
from .services import GmailService

logger = logging.getLogger(__name__)

# A sender-string label: a double-quoted display name followed by
# an angle-bracketed address. The quotes are the discriminator (see
# the module docstring): unquoted ``Name <addr>`` labels are a
# different population and are left alone.
_SENDER_RE = re.compile(r'"[^"]*"\s*<[^<>]*@[^<>]*>')

# A per-label failure with one of these statuses is about that
# label, not the run — the same rule as labels_merge (Gmail can
# refuse a single label with HTTP 400 failedPrecondition, and
# retrying the same call cannot fix it). Skip it with a note and
# keep going; anything else (a 5xx, a network error, a 429 that
# exhausted its retries) still aborts the run.
_SKIPPABLE_HTTP_STATUSES = frozenset({400, 404})


def _skippable_status(exc: HttpError) -> int | None:
    """HTTP status when *exc* is a skippable per-label failure, else None."""
    status = getattr(exc.resp, "status", None)
    return status if status in _SKIPPABLE_HTTP_STATUSES else None


def is_sender_label(name: str) -> bool:
    """True when *name* is a sender-string label (quoted display + address)."""
    return bool(_SENDER_RE.search(name))


@dataclass(frozen=True)
class CleanupSenderGroup:
    """One (oddball label, target brand) group: its messages move together."""

    label: str
    label_id: str
    # The derived brand (``resolve_brand`` output, canonicalized).
    target_brand: str
    # The live label the brand resolves to: the existing label's
    # spelling when a normalized match exists, else the brand itself
    # (the name a created label would carry).
    target_label: str
    # The existing label's ID, or None when the label must be created.
    target_label_id: str | None
    target_is_new: bool
    # Whether ``--exports-dir`` holds a folder of exactly that name.
    target_has_folder: bool
    # Message IDs in this group, in listed order.
    messages: tuple[str, ...] = ()


@dataclass
class CleanupSendersPlan:
    """The full cleanup plan, computed from the live account."""

    groups: list[CleanupSenderGroup] = field(default_factory=list)
    # Oddballs with no messages at all: nothing to move, only delete.
    empty_deletes: list[str] = field(default_factory=list)
    # Oddballs left out of the plan, with the reason each was skipped.
    skipped: list[str] = field(default_factory=list)
    # Where the brand mapping came from.
    brands_source: str = "built-in brands"

    @property
    def labels(self) -> list[str]:
        """Oddball labels in the plan, in label order."""
        seen: list[str] = []
        for group in self.groups:
            if group.label not in seen:
                seen.append(group.label)
        return seen + [name for name in self.empty_deletes if name not in seen]

    @property
    def messages_total(self) -> int:
        """Messages the plan will move."""
        return sum(len(group.messages) for group in self.groups)

    @property
    def distinct_brands(self) -> int:
        """Distinct target brands across all groups."""
        return len({group.target_brand for group in self.groups})

    @property
    def new_labels(self) -> list[str]:
        """Target labels that must be created, in first-seen order."""
        seen: list[str] = []
        for group in self.groups:
            if group.target_is_new and group.target_label not in seen:
                seen.append(group.target_label)
        return seen

    def _per_label_counts(self) -> dict[str, int]:
        """Message count per oddball label, from the groups."""
        counts: dict[str, int] = {}
        for group in self.groups:
            counts[group.label] = counts.get(group.label, 0) + len(group.messages)
        return counts

    @property
    def list_pages(self) -> int:
        """messages.list pages: one per 500 messages under an oddball."""
        return sum(
            math.ceil(count / 500) if count else 0
            for count in self._per_label_counts().values()
        )

    @property
    def batch_modify_calls(self) -> int:
        """batchModify calls: one per 1,000 messages moved, per group."""
        return sum(
            math.ceil(len(group.messages) / 1000) if group.messages else 0
            for group in self.groups
        )

    @property
    def deletes(self) -> int:
        """Oddball labels the apply will delete (groups + empties)."""
        return len(self._per_label_counts()) + len(self.empty_deletes)

    @property
    def estimated_apply_units(self) -> int:
        """Quota units the apply will book, from the plan counts.

        One labels.list (1) for the re-list, one messages.list page
        per 500 messages under an oddball (5 each) for the re-list,
        one batch metadata fetch per message (5 each) for the
        re-derivation, one batchModify per 1,000 moved (50 each),
        one labels.create per new brand label (5 each), one
        labels.delete per oddball (5 each), and one labels.get per
        oddball to re-check it is empty before deleting (1 each).
        The plan itself already spent 1 (list) plus the same list
        pages and metadata fetches to derive the plan; those are not
        in this number.
        """
        return (
            1
            + 5 * self.list_pages
            + 5 * self.messages_total
            + 50 * self.batch_modify_calls
            + 5 * len(self.new_labels)
            + 5 * self.deletes
            + self.deletes
        )


def detect_sender_labels(
    labels: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Live labels that are sender-string labels, in name order.

    System labels are left out first — a system label is never a
    sender string, and it must never be moved or deleted.
    """
    return sorted(
        (
            label
            for label in labels
            if str(label.get("type", "")) != "system"
            and is_sender_label(str(label.get("name", "")))
        ),
        key=lambda item: str(item.get("name", "")),
    )


def _sender_of(message: dict[str, Any]) -> str:
    """The From header of a fetched message, or "" when it has none."""
    payload = message.get("payload", {}) if isinstance(message, dict) else {}
    return headers_dict(payload or {}).get("from", "") or ""


def _resolve_target(
    brand: str,
    live_by_name: dict[str, str],
    normalized_to_name: dict[str, str],
    normalized_system_names: set[str],
) -> tuple[str, str | None, bool] | None:
    """Resolve *brand* to a live label, or None when it cannot be one.

    Returns (target label name, its ID or None, whether it is new).
    The lookup is normalized — a derived ``Trendsource`` lands on
    the live ``TrendSource`` — and system labels are never targets:
    a brand that normalized-matches a system label returns None, so
    the caller skips the group instead of creating a label Gmail
    would refuse or, worse, filing mail under a system label.
    """
    key = _normalize_label_name(brand)
    if key in normalized_system_names:
        return None
    target = normalized_to_name.get(key)
    if target is not None:
        return target, live_by_name[target], False
    return brand, None, True


def build_cleanup_senders_plan(
    service: GmailService,
    *,
    brands_path: Path | None = None,
    exports_dir: Path = Path("exports"),
) -> CleanupSendersPlan:
    """Compute the sender-label cleanup plan from the live account.

    Lists every label, detects the sender-string oddballs, and for
    each one lists its messages and fetches each sender with a batch
    metadata fetch, deriving the brand per message with the relabel's
    ``resolve_brand`` path (built-in ``DEFAULT_BRANDS`` when no
    brands file is given). Groups are one row per (oddball, target
    brand). An oddball whose messages changed mid-fetch (a 400/404
    from the batch fetch) is skipped with a note and the run goes
    on; a group whose brand normalized-matches a system label is
    skipped the same way. An oddball with no messages is a pure
    delete. The plan never trusts the address embedded in the label
    name: a label can hold messages from other senders.
    """
    labels = list_labels(service)
    live_by_name = {
        str(label.get("name", "")): str(label.get("id", ""))
        for label in labels
        if label.get("id")
    }
    user_labels = [label for label in labels if str(label.get("type", "")) != "system"]
    normalized_to_name = {
        _normalize_label_name(str(label.get("name", ""))): str(label.get("name", ""))
        for label in user_labels
    }
    system_names = {
        str(label.get("name", ""))
        for label in labels
        if str(label.get("type", "")) == "system"
    }
    normalized_system_names = {_normalize_label_name(name) for name in system_names}
    brands_map = load_brands(brands_path)
    if brands_path is not None and Path(brands_path).exists():
        brands_source = f"brands file {brands_path}"
    else:
        brands_source = "built-in brands"
    plan = CleanupSendersPlan(brands_source=brands_source)
    for label in detect_sender_labels(labels):
        name = str(label.get("name", ""))
        label_id = str(label.get("id", ""))
        message_ids = list_message_ids(service, label_ids=[label_id])
        if not message_ids:
            plan.empty_deletes.append(name)
            continue
        try:
            fetched = batch_get_message_metadata(service, message_ids, ["From"])
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            note = (
                f"{name!r}: HTTP {status} fetching its messages, "
                "skipped — re-run to retry"
            )
            logger.warning("Skipped sender label: %s", note)
            plan.skipped.append(note)
            continue
        by_brand: dict[str, list[str]] = {}
        for message_id, message in zip(message_ids, fetched, strict=True):
            brand = resolve_brand_from_map(_sender_of(message), brands_map)
            by_brand.setdefault(brand, []).append(message_id)
        for brand in sorted(by_brand):
            resolved = _resolve_target(
                brand, live_by_name, normalized_to_name, normalized_system_names
            )
            if resolved is None:
                note = (
                    f"{name!r}: target brand {brand!r} collides with a "
                    "system label, skipped"
                )
                logger.warning("Skipped sender label: %s", note)
                plan.skipped.append(note)
                continue
            target_label, target_id, target_is_new = resolved
            plan.groups.append(
                CleanupSenderGroup(
                    label=name,
                    label_id=label_id,
                    target_brand=brand,
                    target_label=target_label,
                    target_label_id=target_id,
                    target_is_new=target_is_new,
                    target_has_folder=(exports_dir / target_label).is_dir(),
                    messages=tuple(by_brand[brand]),
                )
            )
    plan.groups.sort(key=lambda group: (group.label, group.target_brand))
    plan.empty_deletes.sort()
    logger.info(
        "Sender-label cleanup plan: %d group(s) across %d oddball(s), "
        "%d new label(s), %d empty delete(s), %d skipped, %d message(s) "
        "to move",
        len(plan.groups),
        len(plan._per_label_counts()),
        len(plan.new_labels),
        len(plan.empty_deletes),
        len(plan.skipped),
        plan.messages_total,
    )
    return plan


def cleanup_senders_plan_summary(plan: CleanupSendersPlan) -> list[str]:
    """The plan as printable lines (no API calls beyond the build)."""
    lines = [
        "Sender-label cleanup plan (from the live label list, per-message derivation):",
        f"  brands from {plan.brands_source}",
    ]
    if not plan.groups and not plan.empty_deletes and not plan.skipped:
        return lines + ["  no sender-string labels found."]
    if plan.groups:
        lines.append(
            f"  {len(plan.groups)} group(s) across "
            f"{len(plan._per_label_counts())} oddball(s) -> "
            f"{plan.distinct_brands} brand(s), "
            f"{len(plan.new_labels)} new label(s) to create, "
            f"{plan.messages_total:,} message(s) to move"
        )
        current_label: str | None = None
        for group in plan.groups:
            if group.label != current_label:
                current_label = group.label
                lines.append(f"    {group.label}:")
            folder = "folder" if group.target_has_folder else "no folder"
            new = " [new label]" if group.target_is_new else ""
            lines.append(
                f"      -> {group.target_label} (brand "
                f"{group.target_brand}){new}, {folder}: "
                f"{len(group.messages):,} message(s)"
            )
    if plan.empty_deletes:
        lines.append(f"  {len(plan.empty_deletes)} empty oddball(s) to delete:")
        for name in plan.empty_deletes:
            lines.append(f"    {name}")
    if plan.skipped:
        lines.append(f"  {len(plan.skipped)} skipped:")
        for note in plan.skipped:
            lines.append(f"    {note}")
    lines.append(
        f"  estimated apply cost: {plan.estimated_apply_units:,} quota "
        f"units ({plan.list_pages} list page(s), "
        f"{plan.messages_total} metadata fetch(es), "
        f"{plan.batch_modify_calls} batchModify call(s), "
        f"{len(plan.new_labels)} label create(s), "
        f"{plan.deletes} label delete(s), "
        f"{plan.deletes} empty re-check(s))"
    )
    return lines


def write_cleanup_senders_plan_csv(plan: CleanupSendersPlan, path: Path) -> Path:
    """Write the plan to a CSV for review before an apply.

    One row per (oddball, target brand) group, in label then brand
    order. Columns are ``label``, ``target_brand``, ``target_label``,
    ``target_is_new``, ``target_has_folder``, ``messages``. Empty
    deletes and skipped oddballs are not rows; they are named in the
    printed summary. The parent directory is created when needed.
    Returns the path written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "label",
                "target_brand",
                "target_label",
                "target_is_new",
                "target_has_folder",
                "messages",
            ],
        )
        writer.writeheader()
        for group in plan.groups:
            writer.writerow(
                {
                    "label": group.label,
                    "target_brand": group.target_brand,
                    "target_label": group.target_label,
                    "target_is_new": str(group.target_is_new).lower(),
                    "target_has_folder": str(group.target_has_folder).lower(),
                    "messages": len(group.messages),
                }
            )
    return path


@dataclass
class CleanupSendersResult:
    """What an apply run did (and what it skipped or failed)."""

    moved: int = 0
    created: list[str] = field(default_factory=list)
    deleted: int = 0
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def apply_cleanup_senders_plan(
    service: GmailService,
    plan: CleanupSendersPlan,
    *,
    brands_path: Path | None = None,
    exports_dir: Path = Path("exports"),
) -> CleanupSendersResult:
    """Execute *plan* against the live account; return a summary.

    The live labels are re-listed and the derivation recomputed, and
    an oddball is acted on only if it is still present with the same
    derivation (the same (oddball, brand) groups over the same
    message sets) — a label that gained or lost a message since the
    plan is skipped, not acted on. Each brand label is created at
    most once per run, only when its normalized lookup still misses
    at the time its first group moves. Each group moves with
    ``batchModify`` (add target, remove oddball); after an oddball's
    groups have all moved it is re-checked empty (one
    ``labels.get``) before it is deleted — a label that still holds
    messages after the move is NOT deleted. A single op Gmail
    refuses with HTTP 400 or 404 is skipped with a note and the run
    continues; anything else still aborts the run. Every op logs
    its own line as it runs, so a long apply never sits silent.
    """
    result = CleanupSendersResult()
    fresh = build_cleanup_senders_plan(
        service, brands_path=brands_path, exports_dir=exports_dir
    )
    # The derivation must match the plan exactly, per oddball: the
    # same (brand -> message set) mapping, no more and no fewer. A
    # label that gained a message since the plan has a different
    # derivation, even when the planned groups are untouched — the
    # new message has no planned home, so the whole oddball waits
    # for a re-plan instead of moving partway and leaving the rest
    # behind under a label about to be deleted.
    fresh_by_label: dict[str, dict[str, frozenset[str]]] = {}
    for group in fresh.groups:
        fresh_by_label.setdefault(group.label, {})[group.target_brand] = frozenset(
            group.messages
        )
    plan_by_label: dict[str, dict[str, frozenset[str]]] = {}
    for group in plan.groups:
        plan_by_label.setdefault(group.label, {})[group.target_brand] = frozenset(
            group.messages
        )
    fresh_empty = set(fresh.empty_deletes)
    live_labels = list_labels(service)
    live = {
        str(item.get("name", "")): str(item.get("id", ""))
        for item in live_labels
        if item.get("id")
    }
    system_names = {
        str(item.get("name", ""))
        for item in live_labels
        if str(item.get("type", "")) == "system"
    }
    normalized_to_name = {
        _normalize_label_name(name): name for name in live if name not in system_names
    }
    created_by_norm: dict[str, str] = {}

    def resolve_target_id(brand: str, target_label: str) -> str | None:
        """The live ID for *brand*'s label, creating it once if needed."""
        key = _normalize_label_name(brand)
        existing = normalized_to_name.get(key)
        if existing is not None:
            return live[existing]
        created = created_by_norm.get(key)
        if created is not None:
            return created
        label_id = create_label(service, target_label)
        created_by_norm[key] = label_id
        live[target_label] = label_id
        normalized_to_name[key] = target_label
        result.created.append(target_label)
        logger.info("Created brand label %r", target_label)
        return label_id

    # Act oddball by oddball, in plan order.
    ordered_labels: list[str] = []
    for group in plan.groups:
        if group.label not in ordered_labels:
            ordered_labels.append(group.label)
    for label in ordered_labels:
        groups = [group for group in plan.groups if group.label == label]
        if fresh_by_label.get(label) != plan_by_label[label]:
            note = (
                f"{label!r} no longer has the planned derivation, "
                "skipped — re-run to re-plan it"
            )
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        label_id = live.get(label)
        if label_id is None:
            note = f"label not found: {label!r}"
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        started = time.monotonic()
        typer.echo(
            f"Re-deriving {label!r} ({sum(len(g.messages) for g in groups):,} "
            "message(s))...",
            err=True,
        )
        for group in groups:
            try:
                target_id = resolve_target_id(group.target_brand, group.target_label)
            except HttpError as exc:
                status = _skippable_status(exc)
                if status is None:
                    raise
                note = (
                    f"create: HTTP {status}: target label "
                    f"{group.target_label!r} for {label!r}"
                )
                logger.warning("Skipped sender cleanup: %s", note)
                result.skipped.append(note)
                continue
            if target_id is None:  # pragma: no cover - defensive
                note = f"no target label for {label!r} -> {group.target_brand!r}"
                logger.warning("Skipped sender cleanup: %s", note)
                result.skipped.append(note)
                continue
            try:
                moved = modify_messages(
                    service,
                    group.messages,
                    add_label_ids=[target_id],
                    remove_label_ids=[label_id],
                )
            except HttpError as exc:
                status = _skippable_status(exc)
                if status is None:
                    raise
                note = f"move: HTTP {status}: {label!r} -> {group.target_label!r}"
                logger.warning("Skipped sender cleanup: %s", note)
                result.skipped.append(note)
                continue
            result.moved += moved
        try:
            detail = get_label(service, label_id)
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            note = f"re-check: HTTP {status}: {label!r} — label NOT deleted"
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        total = detail.get("messagesTotal")
        if total is None:
            note = f"no count for {label!r} after the move — label NOT deleted"
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        if total != 0:
            note = (
                f"{label!r} still holds {total} message(s) after the "
                "move — label NOT deleted"
            )
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        try:
            delete_label(service, label_id)
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            note = f"delete: HTTP {status}: {label!r}"
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        logger.info(
            "Re-derived %r (%d message(s)) and deleted it (%.2fs)",
            label,
            sum(len(g.messages) for g in groups),
            time.monotonic() - started,
        )
        result.deleted += 1
        live.pop(label, None)
        normalized_to_name.pop(_normalize_label_name(label), None)
    for name in plan.empty_deletes:
        if name not in fresh_empty:
            note = f"{name!r} is no longer an empty oddball, skipped"
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        label_id = live.get(name)
        if label_id is None:
            note = f"label not found: {name!r}"
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        try:
            detail = get_label(service, label_id)
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            note = f"re-check: HTTP {status}: {name!r} — label NOT deleted"
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        total = detail.get("messagesTotal")
        if total != 0:
            note = (
                f"{name!r} still holds {total} message(s) — label NOT deleted"
                if total is not None
                else f"no count for {name!r} — label NOT deleted"
            )
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        try:
            delete_label(service, label_id)
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            note = f"delete: HTTP {status}: {name!r}"
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        logger.info("Deleted empty oddball %r", name)
        result.deleted += 1
        live.pop(name, None)
    return result


__all__ = [
    "CleanupSenderGroup",
    "CleanupSendersPlan",
    "CleanupSendersResult",
    "apply_cleanup_senders_plan",
    "build_cleanup_senders_plan",
    "cleanup_senders_plan_summary",
    "detect_sender_labels",
    "is_sender_label",
    "write_cleanup_senders_plan_csv",
]
