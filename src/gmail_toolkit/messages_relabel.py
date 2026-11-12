"""Re-file messages under their brand labels, one sender at a time.

The labels cleanup deleted the per-sender labels, so the messages
under them lost their brand filing — they keep the mail, but nothing
says which brand they belong to. This module puts the brand label
back on them. It deals only with messages; labels themselves are
the labels module's job.

The work is grouped by sender, because that is where the API is
cheapest. A ``from:{address}`` search does the grouping server-side,
so every id it returns belongs to that sender and goes straight into
a ``batchModify`` — no per-message fetch is needed to tell whose mail
it is. Grouping by brand instead would not work: a list response
carries no sender, so the messages would have to be fetched one by
one to sort them out again. One sender costs at least one list call
and one modify call however few messages it has, which is why the
full run is ~2,000 of each rather than ~200 — the per-sender floor
dominates, not the message count.

Two things ride along with the labelling, both optional and both
visible in the plan before anything runs:

* **Archive check.** A message the module touches may be newer
  than the Takeout import, in which case it is not in the local
  archive yet. The check only covers the recent slice — a second
  ``from:{address} after:{date}`` list per sender, where the date is
  the newest message in the local index (or ``--archive-since``) —
  and the messages it finds go through the archive helper, which
  dedupes against the local archive and writes only the missing
  ones. Checking every touched message instead would mean fetching
  each one to learn its Message-ID first, which costs more than the
  labelling itself; the old ones are already archived by
  construction, since they came from the Takeout.
* **Removing labels.** ``batchModify`` adds and removes in the same
  call, so stripping labels costs no extra API calls. Nothing is
  removed by default — the run only adds the brand label. Pass
  ``--remove-labels`` to strip names too (``INBOX`` takes a message
  out of the inbox, which the plan says plainly before it runs).

Senders are processed newest first, by the newest message in the
local index, so if a run is ever interrupted the freshest mail is
filed first. Without an index the plan order is used instead.
"""

from __future__ import annotations

import csv
import logging
import math
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date
from email.utils import parseaddr
from pathlib import Path

from googleapiclient.errors import HttpError

from .gmail_api import (
    _normalize_label_name,
    create_label,
    list_labels,
    list_message_ids,
    modify_messages,
)
from .labels_cleanup import _skippable_status, build_cleanup_plan
from .services import GmailService
from .settings import DEFAULT_SETTINGS, Settings

logger = logging.getLogger(__name__)

# Gmail search takes after: as YYYY/MM/DD.
_ARCHIVE_DATE_FORMAT = "%Y/%m/%d"


@dataclass(frozen=True)
class SenderOp:
    """Re-file one sender's messages under its brand label."""

    sender: str
    brand: str
    # Takeout-time count, summed over the sender's removed labels.
    # It can double-count a message that carried two removed labels;
    # the apply reports the live count instead.
    messages: int

    @property
    def list_calls(self) -> int:
        """List calls to find the sender's messages (500 per page)."""
        return max(1, math.ceil(self.messages / 500))

    @property
    def modify_calls(self) -> int:
        """batchModify calls to label them (1,000 per call)."""
        return math.ceil(self.messages / 1000)


@dataclass
class RelabelPlan:
    """The full relabel plan, computed from the review CSVs."""

    senders: list[SenderOp] = field(default_factory=list)
    # Same address, different brands in the review CSVs: a human
    # call, so the sender is left out of the run entirely.
    conflicts: list[str] = field(default_factory=list)
    # Delete rows whose label carries no sender address (sub-labels
    # like "Retail/#Target"): not addressable by sender. Their
    # messages are still relabelled whenever their sender is
    # processed — the label is only how they were found, not how
    # they are filed — so this is a count, not a loss.
    unaddressable_rows: int = 0
    unaddressable_messages: int = 0
    # Run options, recorded so the summary and the apply agree.
    remove_labels: tuple[str, ...] = ()
    archive_check: bool = True
    archive_since: str | None = None

    @property
    def messages(self) -> int:
        """Takeout-time messages over the senders in the plan."""
        return sum(op.messages for op in self.senders)

    @property
    def estimated_calls(self) -> int:
        """List + modify calls, plus one archive list per sender."""
        calls = sum(op.list_calls + op.modify_calls for op in self.senders)
        if self.archive_check:
            calls += len(self.senders)
        return calls

    @property
    def estimated_units(self) -> int:
        """Quota units for the estimate (list 5, batchModify 50)."""
        units = sum(op.list_calls * 5 + op.modify_calls * 50 for op in self.senders)
        if self.archive_check:
            units += len(self.senders) * 5
        return units


def _sender_newest_dates(exports_dir: Path) -> dict[str, int] | None:
    """Newest message date (epoch) per sender from the index, or None.

    Returns None when there is no usable index, so the caller falls
    back to plan order. Read-only, mirroring count_labels_from_index.
    """
    db_path = exports_dir / "index.db"
    if not db_path.is_file():
        return None
    try:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
        if "sender" not in columns or "date_utc" not in columns:
            return None
        rows = connection.execute(
            "SELECT sender, MAX(date_utc) FROM messages "
            "WHERE date_utc IS NOT NULL GROUP BY sender"
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    return {str(sender): int(newest) for sender, newest in rows}


def _index_newest_date(exports_dir: Path) -> date | None:
    """Newest message date in the index, or None when there is none."""
    dates = _sender_newest_dates(exports_dir)
    if not dates:
        return None
    return date.fromtimestamp(max(dates.values()))


def _order_senders(senders: list[SenderOp], exports_dir: Path) -> list[SenderOp]:
    """Newest first by the index; undated senders keep plan order after."""
    newest = _sender_newest_dates(exports_dir)
    if newest is None:
        return senders
    dated = [op for op in senders if op.sender in newest]
    undated = [op for op in senders if op.sender not in newest]
    dated.sort(key=lambda op: newest[op.sender], reverse=True)
    return dated + undated


def build_relabel_plan(
    review_dir: Path,
    exports_dir: Path = Path("exports"),
    *,
    remove_labels: tuple[str, ...] = (),
    archive_check: bool = True,
    archive_since: str | None = None,
) -> RelabelPlan:
    """Compute the relabel plan from the review CSVs in *review_dir*.

    Only the deleted labels are relabelled: a renamed label already
    carries its brand name, so its messages need nothing. The delete
    rows are grouped by sender address (parsed out of the label);
    rows with no address and addresses claimed by two brands are
    reported, not guessed at. Senders come back newest first (see
    :func:`_order_senders`). Raises ``FileNotFoundError`` when a CSV
    is missing, so the caller can report it plainly.
    """
    cleanup_plan = build_cleanup_plan(review_dir)
    brands_by_sender: dict[str, set[str]] = {}
    messages_by_sender: dict[str, int] = {}
    plan = RelabelPlan(
        remove_labels=remove_labels,
        archive_check=archive_check,
        archive_since=archive_since,
    )
    for delete in cleanup_plan.deletes:
        _name, address = parseaddr(delete.name)
        if "@" not in address:
            plan.unaddressable_rows += 1
            plan.unaddressable_messages += delete.messages
            continue
        brands_by_sender.setdefault(address, set()).add(delete.brand)
        messages_by_sender[address] = (
            messages_by_sender.get(address, 0) + delete.messages
        )
    for sender, brands in sorted(brands_by_sender.items()):
        if len(brands) > 1:
            plan.conflicts.append(
                f"{sender}: conflicting brands {', '.join(sorted(brands))} — skipped"
            )
            continue
        plan.senders.append(
            SenderOp(
                sender=sender,
                brand=next(iter(brands)),
                messages=messages_by_sender[sender],
            )
        )
    plan.senders = _order_senders(plan.senders, exports_dir)
    return plan


def write_plan_csv(plan: RelabelPlan, path: Path) -> Path:
    """Write the plan to a CSV for review before an apply.

    One row per sender, in run order. Columns are ``sender``,
    ``brand``, ``messages`` (takeout-time estimate), ``list_calls``
    and ``modify_calls``. The parent directory is created when
    needed. Returns the path written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["sender", "brand", "messages", "list_calls", "modify_calls"],
        )
        writer.writeheader()
        for op in plan.senders:
            writer.writerow(
                {
                    "sender": op.sender,
                    "brand": op.brand,
                    "messages": op.messages,
                    "list_calls": op.list_calls,
                    "modify_calls": op.modify_calls,
                }
            )
    return path


def plan_summary(plan: RelabelPlan) -> list[str]:
    """The dry-run plan as printable lines (no API calls)."""
    lines = [
        "Messages relabel plan (from brand-label-review/):",
        f"  {len(plan.senders)} sender(s) — one list + batchModify run "
        f"each, re-filing an estimated {plan.messages:,} message(s) "
        f"under their brand label",
        f"  estimated API calls: {plan.estimated_calls:,} "
        f"({plan.estimated_units:,} quota units, about "
        f"{max(1, round(plan.estimated_units / 6000))} minute(s) at "
        f"the per-user limit)",
    ]
    if plan.remove_labels:
        lines.append(
            f"  also removing from every message labelled: "
            f"{', '.join(plan.remove_labels)}"
        )
        if "INBOX" in plan.remove_labels:
            lines.append("    (removing INBOX takes the message out of the inbox)")
    if plan.archive_check:
        lines.append(
            "  archive check: on — recent messages per sender are "
            "checked against the local archive and written when missing"
        )
    else:
        lines.append("  archive check: off")
    if plan.conflicts:
        lines.append(f"  {len(plan.conflicts)} sender(s) skipped (conflicts):")
        for note in plan.conflicts[:5]:
            lines.append(f"    {note}")
        if len(plan.conflicts) > 5:
            lines.append(f"    ... and {len(plan.conflicts) - 5} more")
    if plan.unaddressable_rows:
        lines.append(
            f"  {plan.unaddressable_rows} sub-label row(s) "
            f"({plan.unaddressable_messages:,} messages) carry no sender "
            f"address, so they are not listed separately — their "
            f"messages are relabelled when their sender is processed"
        )
    lines.append(
        "  message counts are takeout-time estimates; a message that "
        "carried two removed labels is counted twice here, and the "
        "live counts will differ (new mail since the Takeout)"
    )
    return lines


@dataclass
class RelabelResult:
    """What an apply run did (and what it skipped)."""

    senders: int = 0
    labeled: int = 0
    created: int = 0
    archived: int = 0
    skipped: list[str] = field(default_factory=list)


def _live_label_ids(service: GmailService) -> dict[str, str]:
    """Live label name -> id, keyed by the normalized name.

    Gmail treats label names as case-insensitive for uniqueness and
    equates separators: a label can exist live as "USPS" while the
    plan names the brand "Usps" (the filter import reused the
    existing casing), or as "Vendetta Online" while the plan says
    "Vendetta-Online". A plain lookup misses both and the create
    then fails 409.
    """
    return {
        _normalize_label_name(str(item.get("name", ""))): str(item.get("id", ""))
        for item in list_labels(service)
        if item.get("id")
    }


def _archive_cutoff(exports_dir: Path, archive_since: str | None) -> str | None:
    """``after:`` date for the archive check, or None to skip it.

    An explicit date wins; otherwise the newest message in the local
    index. None means there is no date to cut on, so the archive
    check cannot run — the caller reports that once, not per sender.
    """
    if archive_since is not None:
        return date.fromisoformat(archive_since).strftime(_ARCHIVE_DATE_FORMAT)
    newest = _index_newest_date(exports_dir)
    if newest is None:
        return None
    return newest.strftime(_ARCHIVE_DATE_FORMAT)


def apply_relabel_plan(
    service: GmailService,
    plan: RelabelPlan,
    *,
    brands_path: Path | None = None,
    exports_dir: Path = Path("exports"),
    save_eml: bool = True,
    settings: Settings | None = None,
) -> RelabelResult:
    """Execute *plan* against the live account; return a summary.

    Brand labels are resolved once (one list call); a missing one is
    created, not duplicated. Each sender is listed, then labelled in
    1,000-message ``batchModify`` chunks — a chunk that fails with
    HTTP 400 or 404 skips the rest of that sender with a note (chunks
    already applied stay applied); anything else still aborts the
    run, because that is about the environment, and re-running
    cleanly is the recovery. A sender with no live messages is
    logged and counted, not an error. The archive check runs after
    the labelling for that sender, so a failure there never blocks
    the labelling itself.
    """
    from .cli.archive_sender import archive_message_ids

    result = RelabelResult()
    # One list call resolves every name to an ID (case-insensitive:
    # see _live_label_ids).
    live = _live_label_ids(service)
    remove_ids: list[str] = []
    for name in plan.remove_labels:
        label_id = live.get(_normalize_label_name(name))
        if label_id is None:
            logger.warning("Skipped remove label: label not found: %r", name)
            result.skipped.append(f"remove label: label not found: {name!r}")
            continue
        remove_ids.append(label_id)
    cutoff = (
        _archive_cutoff(exports_dir, plan.archive_since) if plan.archive_check else None
    )
    if plan.archive_check and cutoff is None:
        note = (
            "archive check skipped: no --archive-since given and no "
            "usable index to take the newest date from"
        )
        logger.warning(note)
        result.skipped.append(note)
    for op in plan.senders:
        brand_id = live.get(_normalize_label_name(op.brand))
        if brand_id is None:
            started = time.monotonic()
            try:
                brand_id = create_label(service, op.brand)
            except HttpError as exc:
                status = _skippable_status(exc)
                raw_status = getattr(getattr(exc, "resp", None), "status", None)
                if raw_status == 409:
                    # The label exists under a different casing or
                    # separators (or was created between the list and
                    # this call). Re-list and look again before
                    # giving up on the sender.
                    live = _live_label_ids(service)
                    brand_id = live.get(_normalize_label_name(op.brand))
                    if brand_id is not None:
                        logger.info("Brand label %r already exists, reused", op.brand)
                    else:
                        logger.warning(
                            "Skipped sender %r: brand label HTTP 409: %r",
                            op.sender,
                            op.brand,
                        )
                        result.skipped.append(
                            f"sender {op.sender!r}: brand label HTTP 409: {op.brand!r}"
                        )
                        continue
                elif status is None:
                    raise
                else:
                    logger.warning(
                        "Skipped sender %r: brand label HTTP %s: %r",
                        op.sender,
                        status,
                        op.brand,
                    )
                    result.skipped.append(
                        f"sender {op.sender!r}: brand label HTTP {status}: {op.brand!r}"
                    )
                    continue
            else:
                live[_normalize_label_name(op.brand)] = brand_id
                logger.info(
                    "Created label %r (%.2fs)", op.brand, time.monotonic() - started
                )
                result.created += 1
        started = time.monotonic()
        try:
            message_ids = list_message_ids(
                service, query=f"from:{op.sender}", settings=settings
            )
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            logger.warning("Skipped sender %r: list HTTP %s", op.sender, status)
            result.skipped.append(f"sender {op.sender!r}: list HTTP {status}")
            continue
        if not message_ids:
            logger.info("Sender %r has no live messages, skipped", op.sender)
            result.skipped.append(f"sender {op.sender!r}: no live messages")
            result.senders += 1
            continue
        labeled_here = 0
        chunk_size = (settings or DEFAULT_SETTINGS).batch_modify_chunk_size
        # Never remove the label being added, however the run was invoked.
        effective_remove = [rid for rid in remove_ids if rid != brand_id]
        failed = False
        for start in range(0, len(message_ids), chunk_size):
            chunk = message_ids[start : start + chunk_size]
            try:
                labeled_here += modify_messages(
                    service,
                    chunk,
                    add_label_ids=[brand_id],
                    remove_label_ids=effective_remove,
                    settings=settings,
                )
            except HttpError as exc:
                status = _skippable_status(exc)
                if status is None:
                    raise
                logger.warning(
                    "Skipped sender %r: batchModify HTTP %s after %d "
                    "message(s) labelled",
                    op.sender,
                    status,
                    labeled_here,
                )
                result.skipped.append(
                    f"sender {op.sender!r}: batchModify HTTP {status} "
                    f"after {labeled_here} message(s) labelled"
                )
                failed = True
                break
        result.labeled += labeled_here
        result.senders += 1
        removed = ", ".join(
            name
            for name in plan.remove_labels
            if live.get(_normalize_label_name(name)) in effective_remove
        )
        if removed:
            logger.info(
                "Labeled %d message(s) from %r -> %r, removed %s (%.2fs)",
                labeled_here,
                op.sender,
                op.brand,
                removed,
                time.monotonic() - started,
            )
        else:
            logger.info(
                "Labeled %d message(s) from %r -> %r (%.2fs)",
                labeled_here,
                op.sender,
                op.brand,
                time.monotonic() - started,
            )
        if failed:
            continue
        if cutoff is None:
            continue
        try:
            recent_ids = list_message_ids(
                service,
                query=f"from:{op.sender} after:{cutoff}",
                settings=settings,
            )
        except HttpError as exc:
            status = _skippable_status(exc)
            if status is None:
                raise
            logger.warning(
                "Skipped archive check for %r: list HTTP %s", op.sender, status
            )
            result.skipped.append(f"sender {op.sender!r}: archive list HTTP {status}")
            continue
        if recent_ids:
            logger.info(
                "Archive check: %d recent message(s) for %r",
                len(recent_ids),
                op.sender,
            )
        try:
            archived, _skipped = archive_message_ids(
                service,
                recent_ids,
                brands_path=brands_path,
                exports_dir=exports_dir,
                save_eml=save_eml,
                quiet=True,
            )
        except HttpError as exc:
            # The archive check is secondary: the labelling above
            # already happened, and a failed check must not strand
            # the remaining senders. Note it and move on — the next
            # run finds the same messages again (the relabel is
            # idempotent, and the archive check re-lists them).
            status = getattr(getattr(exc, "resp", None), "status", None)
            logger.warning("Skipped archive check for %r: HTTP %s", op.sender, status)
            result.skipped.append(f"sender {op.sender!r}: archive check HTTP {status}")
            continue
        result.archived += archived
        if archived:
            logger.info("Archived %d new message(s) from %r", archived, op.sender)
    return result
