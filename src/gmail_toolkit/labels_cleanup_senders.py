"""Clean up sender-string labels: ``labels cleanup-senders``.

The live account still carries 40 labels whose name is a sender's
full From header — a quoted display name followed by an
angle-bracketed address, e.g. ``"Sweet, Becky" <BSweet@novec.com>``
or ``Games/"Blizzard Entertainment, Inc" <noreply@em.blizzard.com>``.
They predate the toolkit's relabel, which only ever used brand
names, so they sit outside the one-label-per-brand structure: the
nested ones file mail under a topic parent that no longer exists as
its own label (the merge deleted the empty parents), and the
top-level ones are bare sender strings with no brand at all.

Detection is the quoted form: a double-quoted display name
followed by ``<address>``. The loose "contains ``<...@...>``" rule
alone is NOT enough — on the real account it also matches 64
unquoted sender labels (``Mary <henriettar88@gmail.com>``,
``Billing/Auto Savers <autosaverstowing@gmail.com>``), which are a
different population (created unquoted, e.g. by filters) and are
left alone. The quoted rule yields exactly the 40: 5 top-level, 35
nested. An unquoted sender label is never an oddball here.

Two op kinds, decided by shape:

- NESTED (``Parent/"Display" <addr>``): MOVE + DELETE. The
  oddball's messages move onto the parent label with ``batchModify``
  (1,000 per call, same as ``labels merge``), then the oddball is
  deleted. The parent must exist as a live label at plan time; if
  it is missing the op is skipped with a note — the move has no
  target to land on, and this command never creates a label. Two
  oddballs sharing a parent both move onto it (additive).
- TOP-LEVEL (``"Display" <addr>``, no ``/``): RENAME. The label is
  renamed to the display name only, via ``labels.patch``: the
  ``<address>`` part and the surrounding quotes are stripped, so
  ``"Sweet, Becky" <BSweet@novec.com>`` becomes ``Sweet, Becky``
  and ``"studentsupport@fullsail.com" <studentsupport@fullsail.com>``
  becomes ``studentsupport@fullsail.com`` (the display name IS the
  address there, which yields a bare-address label, consistent with
  how the merge treats them). The collision check reuses the
  merge's normalized lookup: if the target normalized name already
  exists as a different label, the op is skipped.

Plan-first, following ``labels merge`` / ``labels rename-folders``:
without ``--apply`` the plan prints and nothing changes;
``--plan-output <csv>`` writes every row (``op``, ``label``,
``target``, ``messages``); only ``--apply`` executes. Counts come
from the joined details file when present at its default path,
else a live fetch — the same source logic as ``labels merge`` — and
an unknown count is never treated as zero: a label with no count
is skipped, not planned as empty.

Apply-time re-checks (a stale plan must not act wrongly): the live
labels are re-listed and the oddball set recomputed; an op runs
only on an oddball still present with the same target. For a
MOVE + DELETE the label is re-checked empty (one ``labels.get``)
after the move before it is deleted; if messages remain, the
delete is skipped and reported. For a RENAME the target name is
re-checked still free (normalized) before patching. A per-label
failure is skipped with a note and the run continues; the exit
code is non-zero when anything was skipped or failed.

No other Gmail writes. No folder changes. No index changes.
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

from .gmail_api import (
    _normalize_label_name,
    delete_label,
    fetch_label_details,
    get_label,
    list_labels,
    list_message_ids,
    modify_messages,
    patch_label,
)
from .labels_merge import (
    DEFAULT_DETAILS_PATH,
    LEGACY_DETAILS_PATH,
    load_details_file,
)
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


def display_name(name: str) -> str | None:
    """The display name of a top-level sender label, or None.

    The text before the ``<address>`` part, with surrounding quotes
    stripped: ``"Sweet, Becky" <BSweet@novec.com>`` ->
    ``Sweet, Becky``. An empty display name (``"" <a@b>``) is None —
    there is nothing to rename to.
    """
    before = name.split("<", 1)[0].strip()
    if before.startswith('"') and before.endswith('"') and len(before) >= 2:
        before = before[1:-1]
    before = before.strip()
    return before or None


@dataclass(frozen=True)
class CleanupSenderOp:
    """One sender-label cleanup: a move onto a parent, or a rename."""

    # "move" (nested: messages move to the parent, oddball deleted)
    # or "rename" (top-level: label renamed to its display name).
    op: str
    label: str
    # Move: the parent label. Rename: the display name.
    target: str
    messages: int
    label_id: str


@dataclass
class CleanupSendersPlan:
    """The full cleanup plan, computed from the live label list."""

    ops: list[CleanupSenderOp] = field(default_factory=list)
    # Oddballs left out of the plan, with the reason each was skipped.
    skipped: list[str] = field(default_factory=list)
    # Where the message counts came from (details file or live fetch).
    counts_source: str = "live fetch"

    @property
    def moves(self) -> list[CleanupSenderOp]:
        """Nested ops: messages move to the parent, oddball deleted."""
        return [op for op in self.ops if op.op == "move"]

    @property
    def renames(self) -> list[CleanupSenderOp]:
        """Top-level ops: the label is renamed to its display name."""
        return [op for op in self.ops if op.op == "rename"]

    @property
    def messages_to_move(self) -> int:
        """Messages the move legs will move."""
        return sum(op.messages for op in self.moves)

    @property
    def list_pages(self) -> int:
        """messages.list pages: one per 500 messages under a moved oddball."""
        return sum(
            math.ceil(op.messages / 500) if op.messages else 0 for op in self.moves
        )

    @property
    def batch_modify_calls(self) -> int:
        """batchModify calls: one per 1,000 messages moved."""
        return sum(
            math.ceil(op.messages / 1000) if op.messages else 0 for op in self.moves
        )

    @property
    def estimated_apply_units(self) -> int:
        """Quota units the apply will book, from the plan counts.

        One labels.list (1), one messages.list page per 500 messages
        under a moved oddball (5 each), one batchModify per 1,000
        moved (50 each), one labels.delete per move (5 each), one
        labels.get per move to re-check it is empty before deleting
        (1 each), and one labels.patch per rename (5 each). The plan
        itself already spent 1 (list) plus 5 per label (batched
        details) when the counts were fetched live, or nothing when
        they came from the details file; those are not in this number.
        """
        return (
            1
            + 5 * self.list_pages
            + 50 * self.batch_modify_calls
            + 5 * len(self.moves)
            + len(self.moves)
            + 5 * len(self.renames)
        )


def _load_counts(
    service: GmailService,
    labels: list[dict[str, Any]],
    details_path: Path | None,
) -> tuple[dict[str, int], str]:
    """Message counts by label ID, from a details file or a live fetch.

    The same source logic as ``labels merge``: an explicit path must
    read; otherwise the default paths are tried in order; otherwise
    the counts are fetched live for every label. A label with no
    count anywhere is unknown, never zero — the caller skips it.
    """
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
            total = detail.get("messagesTotal")
            if isinstance(total, int):
                counts_by_id[str(detail.get("id", ""))] = total
    return counts_by_id, counts_source


def detect_sender_labels(
    labels: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Live labels that are sender-string labels, in name order.

    System labels are left out first — a system label is never a
    sender string, and it must never be moved, renamed, or deleted.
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


def build_cleanup_senders_plan(
    service: GmailService, *, details_path: Path | None = None
) -> CleanupSendersPlan:
    """Compute the sender-label cleanup plan from the live account.

    Lists every label, detects the sender-string oddballs, and takes
    message counts from the joined details file when one is given
    (or found at the default path) — otherwise the counts are
    fetched live. A nested oddball whose parent label does not exist
    live is skipped (the move has no target, and this command never
    creates a label); a top-level oddball whose display-name target
    already exists as a different label (normalized) is skipped; an
    oddball with no count anywhere is skipped — an unknown count is
    never zero.
    """
    labels = list_labels(service)
    live_by_name = {
        str(label.get("name", "")): str(label.get("id", ""))
        for label in labels
        if label.get("id")
    }
    normalized_to_name = {_normalize_label_name(name): name for name in live_by_name}
    counts_by_id, counts_source = _load_counts(service, labels, details_path)
    plan = CleanupSendersPlan(counts_source=counts_source)
    for label in detect_sender_labels(labels):
        name = str(label.get("name", ""))
        label_id = str(label.get("id", ""))
        if label_id not in counts_by_id:
            note = f"{name!r}: no message count available, skipped"
            logger.warning("Skipped sender label: %s", note)
            plan.skipped.append(note)
            continue
        messages = counts_by_id[label_id]
        if "/" in name:
            parent = name.split("/", 1)[0]
            if parent not in live_by_name:
                note = (
                    f"{name!r}: parent label {parent!r} does not exist "
                    "live, skipped — move has no target"
                )
                logger.warning("Skipped sender label: %s", note)
                plan.skipped.append(note)
                continue
            plan.ops.append(
                CleanupSenderOp(
                    op="move",
                    label=name,
                    target=parent,
                    messages=messages,
                    label_id=label_id,
                )
            )
        else:
            target = display_name(name)
            if target is None:
                note = f"{name!r}: no display name to rename to, skipped"
                logger.warning("Skipped sender label: %s", note)
                plan.skipped.append(note)
                continue
            clash = normalized_to_name.get(_normalize_label_name(target))
            if clash is not None and clash != name:
                note = (
                    f"{name!r}: rename target {target!r} already exists "
                    f"as {clash!r}, skipped"
                )
                logger.warning("Skipped sender label: %s", note)
                plan.skipped.append(note)
                continue
            plan.ops.append(
                CleanupSenderOp(
                    op="rename",
                    label=name,
                    target=target,
                    messages=messages,
                    label_id=label_id,
                )
            )
    plan.ops.sort(key=lambda op: (op.op, op.label))
    logger.info(
        "Sender-label cleanup plan: %d move(s), %d rename(s), %d "
        "skipped, %d message(s) to move",
        len(plan.moves),
        len(plan.renames),
        len(plan.skipped),
        plan.messages_to_move,
    )
    return plan


def cleanup_senders_plan_summary(plan: CleanupSendersPlan) -> list[str]:
    """The plan as printable lines (no API calls beyond the build)."""
    lines = [
        "Sender-label cleanup plan (from the live label list):",
        f"  counts from {plan.counts_source}",
    ]
    if not plan.ops and not plan.skipped:
        return lines + ["  no sender-string labels found."]
    if plan.moves:
        lines.append(
            f"  {len(plan.moves)} move(s) — each nested oddball's "
            f"messages move to its parent label with batchModify "
            f"(1,000 per call), then the oddball is deleted; "
            f"{plan.messages_to_move:,} message(s) to move"
        )
        for op in plan.moves:
            lines.append(f"    {op.label} -> {op.target}: {op.messages:,} message(s)")
    if plan.renames:
        lines.append(
            f"  {len(plan.renames)} rename(s) — each top-level oddball "
            "is renamed to its display name with labels.patch"
        )
        for op in plan.renames:
            lines.append(f"    {op.label} -> {op.target}: {op.messages:,} message(s)")
    if plan.skipped:
        lines.append(f"  {len(plan.skipped)} skipped:")
        for note in plan.skipped:
            lines.append(f"    {note}")
    lines.append(
        f"  estimated apply cost: {plan.estimated_apply_units:,} quota "
        f"units ({plan.list_pages} list page(s), "
        f"{plan.batch_modify_calls} batchModify call(s), "
        f"{len(plan.moves)} label delete(s), "
        f"{len(plan.moves)} empty re-check(s), "
        f"{len(plan.renames)} label patch(es))"
    )
    return lines


def write_cleanup_senders_plan_csv(plan: CleanupSendersPlan, path: Path) -> Path:
    """Write the plan to a CSV for review before an apply.

    One row per operation, moves first, then renames, each in label
    order. Columns are ``op``, ``label``, ``target``, ``messages``.
    Skipped oddballs are not rows; they are named in the printed
    summary. The parent directory is created when needed. Returns
    the path written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["op", "label", "target", "messages"]
        )
        writer.writeheader()
        for op in plan.ops:
            writer.writerow(
                {
                    "op": op.op,
                    "label": op.label,
                    "target": op.target,
                    "messages": op.messages,
                }
            )
    return path


@dataclass
class CleanupSendersResult:
    """What an apply run did (and what it skipped or failed)."""

    moved: int = 0
    renamed: int = 0
    deleted: int = 0
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def apply_cleanup_senders_plan(
    service: GmailService,
    plan: CleanupSendersPlan,
    *,
    details_path: Path | None = None,
) -> CleanupSendersResult:
    """Execute *plan* against the live account; return a summary.

    The live labels are re-listed and the oddball set recomputed,
    and an op runs only if its oddball is still present with the
    same op and target: a label that vanished or changed since the
    plan is skipped, not acted on. Each move lists the oddball's
    messages by label ID, moves them to the parent with
    ``batchModify`` (add parent, remove oddball), then re-checks
    the oddball is empty (one ``labels.get``) before deleting it —
    a label that still holds messages after the move is NOT
    deleted. Each rename re-checks its target name is still free
    (normalized) before patching. A single op Gmail refuses with
    HTTP 400 or 404 is skipped with a note and the run continues;
    anything else still aborts the run. Every op logs its own line
    as it runs, so a long apply never sits silent.
    """
    result = CleanupSendersResult()
    fresh = build_cleanup_senders_plan(service, details_path=details_path)
    fresh_by_label = {op.label: op for op in fresh.ops}
    live = {
        str(item.get("name", "")): str(item.get("id", ""))
        for item in list_labels(service)
        if item.get("id")
    }
    normalized_to_name = {_normalize_label_name(name): name for name in live}
    for op in plan.ops:
        fresh_op = fresh_by_label.get(op.label)
        if fresh_op is None or fresh_op.op != op.op or fresh_op.target != op.target:
            note = (
                f"{op.op}: {op.label!r} is no longer a sender label "
                f"with target {op.target!r}, skipped"
            )
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        label_id = live.get(op.label)
        if label_id is None:
            note = f"{op.op}: label not found: {op.label!r}"
            logger.warning("Skipped sender cleanup: %s", note)
            result.skipped.append(note)
            continue
        if op.op == "move":
            parent_id = live.get(op.target)
            if parent_id is None:
                note = (
                    f"move: parent label {op.target!r} no longer exists "
                    f"for {op.label!r}, skipped"
                )
                logger.warning("Skipped sender cleanup: %s", note)
                result.skipped.append(note)
                continue
            started = time.monotonic()
            typer.echo(
                f"Moving {op.label!r} ({op.messages:,} message(s)) -> {op.target!r}...",
                err=True,
            )
            try:
                message_ids = list_message_ids(service, label_ids=[label_id])
                moved = modify_messages(
                    service,
                    message_ids,
                    add_label_ids=[parent_id],
                    remove_label_ids=[label_id],
                )
                detail = get_label(service, label_id)
            except HttpError as exc:
                status = _skippable_status(exc)
                if status is None:
                    raise
                note = f"move: HTTP {status}: {op.label!r} -> {op.target!r}"
                logger.warning("Skipped sender cleanup: %s", note)
                result.skipped.append(note)
                continue
            total = detail.get("messagesTotal")
            if total is None:
                note = (
                    f"move: no count for {op.label!r} after the move — "
                    "label NOT deleted"
                )
                logger.warning("Skipped sender cleanup: %s", note)
                result.skipped.append(note)
                continue
            if total != 0:
                note = (
                    f"move: {op.label!r} still holds {total} message(s) "
                    "after the move — label NOT deleted"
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
                note = f"delete: HTTP {status}: {op.label!r}"
                logger.warning("Skipped sender cleanup: %s", note)
                result.skipped.append(note)
                continue
            logger.info(
                "Moved %r (%d message(s)) -> %r and deleted it (%.2fs)",
                op.label,
                moved,
                op.target,
                time.monotonic() - started,
            )
            result.moved += moved
            result.deleted += 1
            live.pop(op.label, None)
        else:  # rename
            clash = normalized_to_name.get(_normalize_label_name(op.target))
            if clash is not None and clash != op.label:
                note = (
                    f"rename: target {op.target!r} is now taken by "
                    f"{clash!r}, {op.label!r} skipped"
                )
                logger.warning("Skipped sender cleanup: %s", note)
                result.skipped.append(note)
                continue
            started = time.monotonic()
            typer.echo(
                f"Renaming {op.label!r} -> {op.target!r}...",
                err=True,
            )
            try:
                patch_label(service, label_id, op.target)
            except HttpError as exc:
                status = _skippable_status(exc)
                if status is None:
                    raise
                note = f"rename: HTTP {status}: {op.label!r}"
                logger.warning("Skipped sender cleanup: %s", note)
                result.skipped.append(note)
                continue
            logger.info(
                "Renamed %r -> %r (%.2fs)",
                op.label,
                op.target,
                time.monotonic() - started,
            )
            result.renamed += 1
            live.pop(op.label, None)
            live[op.target] = label_id
            normalized_to_name[_normalize_label_name(op.target)] = op.target
    return result


__all__ = [
    "CleanupSenderOp",
    "CleanupSendersPlan",
    "CleanupSendersResult",
    "apply_cleanup_senders_plan",
    "build_cleanup_senders_plan",
    "cleanup_senders_plan_summary",
    "detect_sender_labels",
    "display_name",
    "is_sender_label",
    "write_cleanup_senders_plan_csv",
]
