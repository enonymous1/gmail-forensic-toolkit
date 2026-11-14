"""Merge duplicate Gmail labels into one canonical label per brand.

The labels cleanup (2.43.0–2.49.0) left one label per brand for the
brands it knew about, but 33 duplicate pairs survived on the live
account (found 2026-11-13 in the joined label details): the same
brand under two spellings — ``Home Depot`` and ``Homedepot``,
``Pizza Hut`` and ``Pizzahut`` — because the brand derivation
produces both forms (a display name as written, a bare domain
title-cased). They predate the create-time uniqueness check, or came
in through a path that never ran it, so the check never stopped
them; merging alone would re-split on the next relabel or archive
run, so the survivor is also pinned in ``branding`` (the domain
pins in ``DEFAULT_BRANDS`` and the canonical table
``CANONICAL_BRAND_NAMES``), and this module takes its survivor from
that same table — one source of truth.

This module deals only with labels and the messages under them:
each pair's loser label has its messages moved to the survivor with
``batchModify`` (1,000 per call), then the loser is deleted. The
same plan also deletes every other empty user label (207 on the
real account, 2026-11-13) — a label holding no messages has nothing
to move, so it is a pure delete. Empty system labels are never
deleted, and the plan names the ones it excluded. It does not touch
non-empty labels outside a duplicate pair.

The plan is built from the live account (list, then details for
just the paired labels, so the plan carries exact message counts)
and printed before anything runs; ``labels merge`` defaults to the
plan, and only ``--apply`` executes it.
"""

from __future__ import annotations

import csv
import json
import logging
import math
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import typer
from googleapiclient.errors import HttpError

from .branding import CANONICAL_BRAND_NAMES
from .gmail_api import (
    _normalize_label_name,
    create_label,
    delete_label,
    fetch_label_details,
    get_label,
    list_labels,
    list_message_ids,
    modify_messages,
)
from .services import GmailService

logger = logging.getLogger(__name__)

# The joined details file `labels details` writes, when the plan
# runs from the working directory that holds it. The derived root is
# checked first; the old exports/ location is the fallback for
# accounts that have not migrated yet. Counts come from this file
# when it exists, so the plan costs one list call instead of a full
# live details fetch; without it the counts are fetched live for
# every label.
DEFAULT_DETAILS_PATH = (
    Path("derived") / "labels" / "details" / "joined_label_details.json"
)
LEGACY_DETAILS_PATH = (
    Path("exports") / "labels" / "details" / "joined_label_details.json"
)

# A per-label failure with one of these statuses is about that
# label, not the run — the same rule as labels_cleanup (Gmail can
# refuse a single label with HTTP 400 failedPrecondition, and
# retrying the same call cannot fix it). Skip it with a note and
# keep going; anything else (a 5xx, a network error, a 429 that
# exhausted its retries) still aborts the run.
_SKIPPABLE_HTTP_STATUSES = frozenset({400, 404})


def _skippable_status(exc: HttpError) -> int | None:
    """HTTP status when *exc* is a skippable per-label failure, else None."""
    status = getattr(exc.resp, "status", None)
    return status if status in _SKIPPABLE_HTTP_STATUSES else None


@dataclass(frozen=True)
class MergeOp:
    """Move one loser label's messages to its survivor, then delete it."""

    survivor: str
    loser: str
    loser_messages: int
    survivor_messages: int


@dataclass(frozen=True)
class MergeDeleteOp:
    """Delete one label outright (it holds no messages)."""

    name: str
    messages: int = 0


@dataclass
class MergePlan:
    """The full merge plan, computed from the live label list."""

    merges: list[MergeOp] = field(default_factory=list)
    deletes: list[MergeDeleteOp] = field(default_factory=list)
    # Empty user labels outside a duplicate pair, also pure deletes.
    empty_deletes: list[MergeDeleteOp] = field(default_factory=list)
    # Groups left out of the plan because a member's detail fetch
    # failed: a missing count must never read as zero, or the plan
    # could delete a label holding mail without moving it.
    skipped: list[str] = field(default_factory=list)
    # Empty system labels, named so the plan shows they were seen
    # and excluded — system labels are never deleted.
    empty_system_labels: list[str] = field(default_factory=list)
    # Where the message counts came from (details file or live fetch).
    counts_source: str = "live fetch"

    @property
    def messages_to_move(self) -> int:
        """Messages the merge legs will move."""
        return sum(op.loser_messages for op in self.merges)

    @property
    def label_calls(self) -> int:
        """Label calls for the plan: one delete per loser and per delete."""
        return len(self.merges) + len(self.deletes) + len(self.empty_deletes)

    @property
    def delete_count(self) -> int:
        """Pure deletes: duplicate-pair sides plus other empty labels."""
        return len(self.deletes) + len(self.empty_deletes)

    @property
    def batch_modify_calls(self) -> int:
        """batchModify calls: one per 1,000 messages moved, per pair."""
        return sum(
            math.ceil(op.loser_messages / 1000) if op.loser_messages else 0
            for op in self.merges
        )

    @property
    def list_pages(self) -> int:
        """messages.list pages: one per 500 messages under a loser."""
        return sum(
            math.ceil(op.loser_messages / 500) if op.loser_messages else 0
            for op in self.merges
        )

    @property
    def estimated_apply_units(self) -> int:
        """Quota units the apply will book, from the plan counts.

        One labels.list (1), one messages.list page per 500 messages
        under a loser (5 each), one batchModify per 1,000 moved (50
        each), one labels.delete per loser and per delete (5 each),
        and one labels.get per delete to re-check it is still empty
        before deleting (1 each). The plan itself already spent 1
        (list) plus 5 per paired label (batched details) when the
        counts were fetched live, or nothing when they came from the
        details file; those are not in this number.
        """
        return (
            1
            + 5 * self.list_pages
            + 50 * self.batch_modify_calls
            + 5 * self.label_calls
            + self.delete_count
        )


def detect_duplicate_pairs(
    labels: Iterable[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Group live labels that normalize to the same name.

    The key is the one Gmail compares label names by (casefolded,
    separators stripped — see :func:`gmail_api._normalize_label_name`).
    System labels never merge or delete, so they are left out before
    grouping; a group with one user label is not a pair. Groups are
    returned in normalized-key order, members in name order, so the
    plan is deterministic.
    """
    by_key: dict[str, list[dict[str, Any]]] = {}
    for label in labels:
        if str(label.get("type", "")) == "system":
            continue
        name = str(label.get("name", ""))
        if not name:
            continue
        by_key.setdefault(_normalize_label_name(name), []).append(label)
    return [
        sorted(group, key=lambda item: str(item.get("name", "")))
        for key, group in sorted(by_key.items())
        if len(group) > 1
    ]


def pick_survivor(names: list[str], messages: dict[str, int]) -> str:
    """The survivor for a duplicate group: the canonical spelling.

    The canonical table decides when it knows the pair; otherwise the
    fallback is the member with a space (the as-written form), then
    the member holding the most messages, then the alphabetically
    first — deterministic, so the same live state always plans the
    same survivor.
    """
    if not names:
        raise ValueError("pick_survivor needs at least one name")
    key = _normalize_label_name(names[0])
    canonical = CANONICAL_BRAND_NAMES.get(key)
    if canonical is not None and canonical in names:
        return canonical
    spaced = [name for name in names if " " in name]
    if len(spaced) == 1:
        return spaced[0]
    return sorted(names, key=lambda name: (-messages.get(name, 0), name))[0]


def load_details_file(path: Path) -> dict[str, int] | None:
    """messagesTotal by label ID from a joined details file.

    The shape `labels details` writes: a JSON array of per-label
    details. Returns None when the file is missing, unreadable, or
    not that shape — the caller falls back to a live fetch.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    counts: dict[str, int] = {}
    for entry in data:
        if not isinstance(entry, dict):
            return None
        label_id = entry.get("id")
        total = entry.get("messagesTotal")
        if not isinstance(label_id, str) or not isinstance(total, int):
            return None
        counts[label_id] = total
    return counts


def build_merge_plan(
    service: GmailService, *, details_path: Path | None = None
) -> MergePlan:
    """Compute the merge plan from the live account.

    Lists every label, groups the normalized duplicates, and takes
    message counts from the joined details file when one is given
    (or found at the default path, where `labels details` writes
    it) — otherwise the counts are fetched live for every label, so
    the plan carries exact counts without a prior details run. A
    group with no messages anywhere is pure deletes; otherwise the
    survivor keeps its messages and every other member's messages
    move to it. Every other empty user label is a pure delete too;
    empty system labels are recorded and excluded, never deleted.
    A label with no count anywhere is unknown, never zero, so it is
    left out of the plan either way.
    """
    labels = list_labels(service)
    groups = detect_duplicate_pairs(labels)
    counts_by_id: dict[str, int] | None = None
    counts_source = "live fetch"
    if details_path is not None:
        counts_by_id = load_details_file(details_path)
        if counts_by_id is None:
            raise ValueError(f"Cannot read label details from {details_path}")
        counts_source = f"details file {details_path}"
    else:
        for candidate in (DEFAULT_DETAILS_PATH, LEGACY_DETAILS_PATH):
            counts_by_id = load_details_file(candidate)
            if counts_by_id is not None:
                counts_source = f"details file {candidate}"
                if candidate == LEGACY_DETAILS_PATH:
                    logger.info(
                        "Label details read from %s (old location); "
                        "run `exports migrate` to move it to derived/",
                        candidate,
                    )
                    typer.echo(
                        "Note: details read from the old location "
                        f"{candidate}; run `exports migrate` to move "
                        "it to derived/.",
                        err=True,
                    )
                break
    if counts_by_id is None:
        typer.echo(f"Fetching live details for {len(labels):,} label(s)...", err=True)
        counts_by_id = {}
        for detail in fetch_label_details(service, labels):
            # Only an integer count is usable; a detail without one
            # is unknown, never zero.
            total = detail.get("messagesTotal")
            if isinstance(total, int):
                counts_by_id[str(detail.get("id", ""))] = total
    plan = MergePlan(counts_source=counts_source)
    for group in groups:
        names = [str(label.get("name", "")) for label in group]
        missing = [
            name
            for name, label in zip(names, group, strict=True)
            if str(label.get("id", "")) not in counts_by_id
        ]
        if missing:
            # A missing detail is an unknown count, never zero.
            logger.warning(
                "Skipped duplicate group %r: no detail for %r",
                names,
                missing,
            )
            plan.skipped.append(
                f"{', '.join(names)} (no detail for {', '.join(missing)})"
            )
            continue
        counts = {
            name: counts_by_id[str(label.get("id", ""))]
            for name, label in zip(names, group, strict=True)
        }
        if all(count == 0 for count in counts.values()):
            for name in names:
                plan.deletes.append(MergeDeleteOp(name=name))
            continue
        survivor = pick_survivor(names, counts)
        # A canonical survivor that is not live yet (a future pair
        # whose pinned spelling no label carries) is created at apply
        # time; the plan still counts the move against it.
        if survivor not in names:
            names = [*names, survivor]
            counts[survivor] = 0
        for name in names:
            if name == survivor:
                continue
            # A loser holding nothing is a pure delete, not a merge:
            # there is nothing to move, so it joins the deletes.
            if counts[name] == 0:
                plan.deletes.append(MergeDeleteOp(name=name))
                continue
            plan.merges.append(
                MergeOp(
                    survivor=survivor,
                    loser=name,
                    loser_messages=counts[name],
                    survivor_messages=counts[survivor],
                )
            )
    planned = {op.name for op in plan.deletes} | {op.loser for op in plan.merges}
    for label in labels:
        label_id = str(label.get("id", ""))
        name = str(label.get("name", ""))
        if label_id not in counts_by_id or not name:
            continue
        if str(label.get("type", "")) == "system":
            if counts_by_id[label_id] == 0:
                plan.empty_system_labels.append(name)
            continue
        if counts_by_id[label_id] == 0 and name not in planned:
            plan.empty_deletes.append(MergeDeleteOp(name=name))
    plan.empty_deletes.sort(key=lambda op: op.name)
    plan.empty_system_labels.sort()
    return plan


def write_merge_plan_csv(plan: MergePlan, path: Path) -> Path:
    """Write the plan to a CSV for review before an apply.

    One row per operation, merges first, then deletes. Columns are
    ``operation``, ``survivor``, ``loser``, ``messages`` — a merge's
    ``messages`` is the loser's count (what moves), a delete's
    ``survivor`` is empty and its ``messages`` is 0. The parent
    directory is created when needed. Returns the path written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["operation", "survivor", "loser", "messages"]
        )
        writer.writeheader()
        for merge in plan.merges:
            writer.writerow(
                {
                    "operation": "merge",
                    "survivor": merge.survivor,
                    "loser": merge.loser,
                    "messages": merge.loser_messages,
                }
            )
        for delete in plan.deletes:
            writer.writerow(
                {
                    "operation": "delete",
                    "survivor": "",
                    "loser": delete.name,
                    "messages": delete.messages,
                }
            )
        for delete in plan.empty_deletes:
            writer.writerow(
                {
                    "operation": "delete",
                    "survivor": "",
                    "loser": delete.name,
                    "messages": delete.messages,
                }
            )
    return path


def merge_plan_summary(plan: MergePlan) -> list[str]:
    """The plan as printable lines (no API calls beyond the build)."""
    lines = [
        "Label merge plan (from the live label list):",
        f"  counts from {plan.counts_source}",
    ]
    if not plan.merges and not plan.deletes and not plan.empty_deletes:
        return lines + ["  no duplicate labels found."]
    if plan.merges:
        lines.append(
            f"  {len(plan.merges)} merge(s) — each loser's messages move "
            f"to its survivor with batchModify (1,000 per call), then "
            f"the loser is deleted; {plan.messages_to_move:,} message(s) "
            f"to move"
        )
    if plan.delete_count:
        lines.append(
            f"  {plan.delete_count} delete(s) — {len(plan.deletes)} "
            f"duplicate-pair side(s) and {len(plan.empty_deletes)} other "
            f"empty label(s), no messages to move"
        )
    if plan.empty_system_labels:
        lines.append(
            f"  {len(plan.empty_system_labels)} empty system label(s) "
            f"excluded — system labels are never deleted: "
            f"{', '.join(plan.empty_system_labels)}"
        )
    if plan.skipped:
        lines.append(f"  {len(plan.skipped)} skipped (no detail):")
        for note in plan.skipped:
            lines.append(f"    {note}")
    lines.append(
        f"  estimated apply cost: {plan.estimated_apply_units:,} quota "
        f"units ({plan.list_pages} list page(s), "
        f"{plan.batch_modify_calls} batchModify call(s), "
        f"{plan.label_calls} label delete(s), "
        f"{plan.delete_count} empty re-check(s))"
    )
    return lines


@dataclass
class MergeResult:
    """What an apply run did (and what it skipped)."""

    merged: int = 0
    deleted: int = 0
    moved: int = 0
    skipped: list[str] = field(default_factory=list)


def apply_merge_plan(service: GmailService, plan: MergePlan) -> MergeResult:
    """Execute *plan* against the live account; return a summary.

    Each merge lists the loser's messages by label ID, moves them to
    the survivor with ``batchModify`` (add survivor, remove loser),
    then deletes the loser; a survivor that is not live yet is
    created first. Each pure delete re-checks the label is still
    empty (one ``labels.get``) before deleting it, since the plan's
    counts may come from a details file written earlier and mail may
    have arrived since; a label that gained mail is skipped. A label
    named in the plan but absent from the live account is skipped
    with a note, not a failure — the list may be stale. A single pair
    whose move or delete fails with HTTP 400 or 404 is likewise
    skipped with a note and the run continues: one label Gmail
    refuses cannot be allowed to abort the other pairs. Anything else
    still aborts the run. Every pair logs its own line as it runs, so
    a long apply never sits silent.
    """
    result = MergeResult()
    # One list call resolves every name to an ID.
    live = {
        str(item.get("name", "")): str(item.get("id", ""))
        for item in list_labels(service)
        if item.get("id")
    }
    for merge in plan.merges:
        survivor_id = live.get(merge.survivor)
        if survivor_id is None:
            started = time.monotonic()
            try:
                survivor_id = create_label(service, merge.survivor)
            except HttpError as exc:
                status = _skippable_status(exc)
                if status is None:
                    raise
                logger.warning(
                    "Skipped merge: HTTP %s creating survivor: %r",
                    status,
                    merge.survivor,
                )
                result.skipped.append(
                    f"merge: HTTP {status} creating survivor: {merge.survivor!r}"
                )
                continue
            logger.info(
                "Created survivor label %r (%.2fs)",
                merge.survivor,
                time.monotonic() - started,
            )
            live[merge.survivor] = survivor_id
        loser_id = live.get(merge.loser)
        if loser_id is None:
            logger.warning("Skipped merge: label not found: %r", merge.loser)
            result.skipped.append(f"merge: label not found: {merge.loser!r}")
            continue
        started = time.monotonic()
        typer.echo(
            f"Merging {merge.loser!r} ({merge.loser_messages:,} message(s)) "
            f"-> {merge.survivor!r}...",
            err=True,
        )
        try:
            message_ids = list_message_ids(service, label_ids=[loser_id])
            moved = modify_messages(
                service,
                message_ids,
                add_label_ids=[survivor_id],
                remove_label_ids=[loser_id],
            )
            delete_label(service, loser_id)
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            logger.warning(
                "Skipped merge: HTTP %s: %r -> %r",
                status,
                merge.loser,
                merge.survivor,
            )
            result.skipped.append(
                f"merge: HTTP {status}: {merge.loser!r} -> {merge.survivor!r}"
            )
            continue
        logger.info(
            "Merged %r (%d message(s)) -> %r (%.2fs)",
            merge.loser,
            moved,
            merge.survivor,
            time.monotonic() - started,
        )
        result.merged += 1
        result.moved += moved
        live.pop(merge.loser, None)
    for delete in [*plan.deletes, *plan.empty_deletes]:
        label_id = live.get(delete.name)
        if label_id is None:
            logger.warning("Skipped delete: label not found: %r", delete.name)
            result.skipped.append(f"delete: label not found: {delete.name!r}")
            continue
        started = time.monotonic()
        # The plan's count may come from a details file written
        # earlier, and mail may have arrived under the label since.
        # Re-check it is still empty before deleting: deleting a
        # label strips it from its messages, so a label that gained
        # mail must be skipped, not deleted. An unknown count is not
        # zero either.
        try:
            detail = get_label(service, label_id)
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            logger.warning("Skipped delete: HTTP %s: %r", status, delete.name)
            result.skipped.append(f"delete: HTTP {status}: {delete.name!r}")
            continue
        total = detail.get("messagesTotal")
        if total is None:
            logger.warning("Skipped delete: no count for %r", delete.name)
            result.skipped.append(f"delete: no count for {delete.name!r}")
            continue
        if total != 0:
            logger.warning(
                "Skipped delete: no longer empty (%d message(s)): %r",
                total,
                delete.name,
            )
            result.skipped.append(
                f"delete: no longer empty ({total} message(s)): {delete.name!r}"
            )
            continue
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
        live.pop(delete.name, None)
    return result


__all__ = [
    "DEFAULT_DETAILS_PATH",
    "LEGACY_DETAILS_PATH",
    "MergeDeleteOp",
    "MergeOp",
    "MergePlan",
    "MergeResult",
    "apply_merge_plan",
    "build_merge_plan",
    "detect_duplicate_pairs",
    "load_details_file",
    "merge_plan_summary",
    "pick_survivor",
    "write_merge_plan_csv",
]
