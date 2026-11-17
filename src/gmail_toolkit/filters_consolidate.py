"""Merge per-sender Gmail filters into per-domain filters: ``filters consolidate``.

The account carries one filter per sender (998 live at the last
count), and many senders share a domain and the same actions — nine
``@trendsource.com`` filters, eleven ``@prismintelligence.com``
filters, and so on. One filter whose criteria is the bare domain
(``from: trendsource.com`` — Gmail's ``from:`` matches any address
at the domain) does the work of all of them, so the consolidation
replaces each such group with a single domain filter. Grouping by
domain alone is wrong — a domain is not a brand: ``aol.com`` splits
``Pops`` vs ``Steve Lyon``, a survey platform's domain serves
different clients, one game studio's domain serves several games.
A domain consolidates only when its filters agree on one label
value (compared normalized: casefolded, separators stripped, the
same key ``labels merge`` uses); a domain whose filters disagree
on the label is skipped whole with reason ``label-conflict``.

Eligibility — a filter participates only when all of these hold:

* its criteria is exactly ``{"from": <single address>}`` — one
  ``@``, no spaces, no ``OR``; any other criterion (subject, to,
  query, hasAttachment, size, ...) excludes it, and a filter whose
  ``from`` is already a bare domain is already consolidated;
* its domain has more than one eligible filter — a single filter
  has nothing to merge with, and replacing it with a domain filter
  would widen its match instead of merging duplicates.

The replacement's action is the union the brief allows: the
agreed label value when any member has one (a member without a
label gains it), archive when every member archives (always true
on the real account), never-spam when any member has it (a member
without it gains it). Star, mark-read, mark-important and
forwarding are never unioned: a difference across members blocks
the domain, and a unanimous value is carried over unchanged.
Anything the API cannot recreate — a delete (``TRASH`` in
``addLabelIds`` is refused with HTTP 400), ``SPAM`` in
``addLabelIds``, a category label, a user label in
``removeLabelIds`` — blocks the domain instead of creating a
weaker filter. Nothing is silently dropped.

Two plan sources. The default plans from the live account:
``filters.list`` (looped until the returned ID set is identical
three calls in a row — the call returns a partial, growing
superset live, so one call is not the list) plus ``labels.list``
(one unit) to resolve label IDs to names for display and
normalized comparison. That live list is partial — the first live
plan (2.66.0) saw only 472 of ~999 filters, and the missing half
hid label conflicts the guard was supposed to catch
(``alta360research.com`` and ``elitecxs.com`` planned under one
label while Gigspot-labelled filters at both domains never
showed). So ``--from-xml <mailFilters.xml>`` plans from a fresh
web-UI export instead: the XML is the grouping source (the
complete roster — the export lists every filter), and the live
list is used only for filter IDs (each XML member is matched to
exactly one live filter by from-address plus action signature)
and verification. A member with no live match is reported as
unmatched, never deleted, and the domain still consolidates —
the replacement covers its mail either way. Matching is never by
from-address alone: duplicates with different actions exist (the
same sender holding one unlabelled+neverSpam filter and one
labelled filter), so only an action-identical live filter pairs.

Re-run cleanup. A domain that already has a bare-domain filter
is no longer skipped outright: each of its per-sender filters is
examined, and one is deletable when the domain filter's actions
cover it — its label (if any) normalizes to the domain filter's
label, and every flag it carries (archive, never-spam, star,
mark-read, mark-important, never-important, forwarding) is one
the domain filter also carries. A straggler with a different
label than the domain filter is kept (deleting it would lose
that filing — the alta360research Gigspot case); a straggler
with extra criteria is kept too. The domain filter itself is
never deleted. Cleanup rows have status ``cleanup`` (deletes
only, creates 0); fresh consolidations stay ``consolidate``.

Apply is plan-first like every other mutating command: without
``--apply`` the plan prints and nothing changes; ``--plan-output``
writes it; only ``--apply`` executes. The apply re-lists live and
recomputes the plan from scratch (from the same XML file when
``--from-xml`` was passed — pass the same file), and a domain
whose membership or actions changed since the plan is skipped
whole. Then per domain, in order: delete that domain's old
filters by live ID, create the replacement, and verify it exists
live (``filters.get`` on the returned ID) before moving to the
next domain; cleanup domains only delete. Deletes come before
the create in each domain because the account caps at 1,000
filters and sits near it — the live count never exceeds its
starting value. A create that fails leaves that domain's old
filters deleted; its mail still arrives, in the inbox unlabeled,
until a replacement is created — the summary says so. Filters
the partial list never showed are never touched: they stay live,
still apply, and are reported as possible stragglers when the
list did not stabilize.

API-created filters apply to new mail only. Existing mail is
already labelled by the earlier relabel, so no retro-application
is built. Quota: filters.list 1, labels.list 1, each filter
create/delete/get 5, all through the existing pacer.
"""

from __future__ import annotations

import csv
import hashlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import typer
from googleapiclient.errors import HttpError

from .cli.filters import parse_web_ui_filters_xml
from .gmail_api import (
    _normalize_label_name,
    create_filter,
    delete_filter,
    get_filter,
    list_filters_stabilized,
    list_labels,
)
from .services import GmailService

logger = logging.getLogger(__name__)

# Calls per domain that stay cheap and exact: one labels.list (1
# unit) for the plan's label names, one stabilized filters.list loop
# (1 unit per call) for the plan and again for the apply's recompute.
_LIST_CALLS_CAP = 10
_STABLE_ROUNDS = 3

# A per-filter failure with one of these statuses is about that
# filter, not the run — the same rule as labels_merge /
# labels_cleanup_senders (Gmail can refuse a single filter with
# HTTP 400, and retrying the same call cannot fix it). Skip it with
# a note and keep going; anything else still aborts the run.
_SKIPPABLE_HTTP_STATUSES = frozenset({400, 404})

# addLabelIds entries the API accepts (besides user label IDs):
# STARRED and IMPORTANT are system labels the API lets a filter
# add. TRASH and SPAM in addLabelIds are refused with HTTP 400,
# and category labels are not representable as filter actions.
_ADD_SYSTEM_OK = frozenset({"STARRED", "IMPORTANT"})
_ADD_SYSTEM_REFUSED = frozenset({"TRASH", "SPAM"})

# removeLabelIds entries the API accepts: the system labels the
# web UI's actions map to. A user label or a category label in
# removeLabelIds is refused with HTTP 400.
_REMOVE_SYSTEM_OK = frozenset({"INBOX", "SPAM", "UNREAD", "IMPORTANT"})

_OR_RE = re.compile(r"\bOR\b", re.IGNORECASE)


def _skippable_status(exc: HttpError) -> int | None:
    """HTTP status when *exc* is a skippable per-filter failure, else None."""
    status = getattr(exc.resp, "status", None)
    return status if status in _SKIPPABLE_HTTP_STATUSES else None


def _is_single_address(value: str) -> bool:
    """True when *value* is one bare address (``local@domain``)."""
    if value.count("@") != 1 or " " in value or _OR_RE.search(value):
        return False
    local, domain = value.split("@")
    return bool(local) and bool(domain)


@dataclass(frozen=True)
class MemberFilter:
    """One eligible member filter: its live ID and its from address."""

    filter_id: str
    from_address: str


@dataclass(frozen=True)
class _MemberAction:
    """A member filter's action, parsed into the replacement's terms."""

    # User label IDs in addLabelIds (deduped, in listed order).
    label_ids: tuple[str, ...] = ()
    archive: bool = False
    never_spam: bool = False
    star: bool = False
    mark_read: bool = False
    mark_important: bool = False
    never_important: bool = False
    forward_to: str | None = None
    # Set when the action cannot be recreated via the API create
    # call at all — the domain is blocked rather than weakened.
    unrepresentable: str | None = None
    # Set on an action key or label ID this parser does not know.
    unknown: str | None = None


def _parse_action(action: dict[str, Any], user_label_ids: set[str]) -> _MemberAction:
    """Parse one live filter's action into the replacement's terms."""
    unknown_keys = sorted(set(action) - {"addLabelIds", "removeLabelIds", "forwardTo"})
    if unknown_keys:
        return _MemberAction(
            unknown=f"unknown action key(s): {', '.join(unknown_keys)}"
        )
    label_ids: list[str] = []
    star = mark_important = False
    for label_id in action.get("addLabelIds") or []:
        label_id = str(label_id)
        if label_id in user_label_ids:
            if label_id not in label_ids:
                label_ids.append(label_id)
        elif label_id in _ADD_SYSTEM_OK:
            if label_id == "STARRED":
                star = True
            else:
                mark_important = True
        elif label_id in _ADD_SYSTEM_REFUSED or label_id.startswith("CATEGORY_"):
            return _MemberAction(
                unrepresentable=(f"adds {label_id} — the API refuses it in addLabelIds")
            )
        else:
            return _MemberAction(unknown=f"unknown addLabelIds entry: {label_id}")
    archive = never_spam = mark_read = never_important = False
    for label_id in action.get("removeLabelIds") or []:
        label_id = str(label_id)
        if label_id not in _REMOVE_SYSTEM_OK:
            return _MemberAction(
                unrepresentable=(
                    f"removes {label_id} — the API refuses it in removeLabelIds"
                )
            )
        if label_id == "INBOX":
            archive = True
        elif label_id == "SPAM":
            never_spam = True
        elif label_id == "UNREAD":
            mark_read = True
        else:
            never_important = True
    forward_to = action.get("forwardTo")
    if forward_to is not None and not str(forward_to):
        forward_to = None
    return _MemberAction(
        label_ids=tuple(label_ids),
        archive=archive,
        never_spam=never_spam,
        star=star,
        mark_read=mark_read,
        mark_important=mark_important,
        never_important=never_important,
        forward_to=str(forward_to) if forward_to is not None else None,
    )


def _action_signature(parsed: _MemberAction) -> tuple[Any, ...]:
    """The identity a live filter is matched by: from-address plus action.

    Label IDs are sorted: the API's ``addLabelIds`` is a set, so
    listing order must not split identical filters.
    """
    return (
        tuple(sorted(parsed.label_ids)),
        parsed.archive,
        parsed.never_spam,
        parsed.star,
        parsed.mark_read,
        parsed.mark_important,
        parsed.never_important,
        parsed.forward_to,
    )


@dataclass(frozen=True)
class _Cover:
    """What an existing domain filter already does for its domain.

    The union over every bare-domain filter for the domain (in
    practice there is one): a straggler is deletable when everything
    it does is in here. ``label_id``/``label_name`` are the single
    agreed label when the cover carries exactly one normalized
    label value, else None — the row still displays the union
    booleans, and the signature keeps the full key set.
    """

    label_keys: frozenset[str] = frozenset()
    label_id: str | None = None
    label_name: str | None = None
    archive: bool = False
    never_spam: bool = False
    star: bool = False
    mark_read: bool = False
    mark_important: bool = False
    never_important: bool = False
    forward_tos: frozenset[str] = frozenset()

    @property
    def forward_to_single(self) -> str | None:
        """The one forwarding address, when the cover has exactly one."""
        if len(self.forward_tos) == 1:
            return next(iter(self.forward_tos))
        return None


def _covering_action(
    actions: list[_MemberAction], label_names: dict[str, str]
) -> tuple[_Cover | None, str | None]:
    """The union cover of a domain's bare-domain filters, or an error.

    Returns ``(cover, None)`` on success and ``(None, reason)``
    when a domain filter's action cannot be understood — the
    domain then waits rather than deleting on a guess.
    """
    label_keys: dict[str, tuple[str, str]] = {}
    for parsed in actions:
        if parsed.unknown is not None:
            return None, f"domain filter: {parsed.unknown}"
        if parsed.unrepresentable is not None:
            return None, f"domain filter: {parsed.unrepresentable}"
        for member_label_id in parsed.label_ids:
            name = label_names.get(member_label_id)
            if name is None:
                return None, f"domain filter: unresolved label id {member_label_id}"
            key = _normalize_label_name(name)
            if key not in label_keys:
                label_keys[key] = (member_label_id, name)
    label_id: str | None = None
    label_name: str | None = None
    if len(label_keys) == 1:
        label_id, label_name = next(iter(label_keys.values()))
    return _Cover(
        label_keys=frozenset(label_keys),
        label_id=label_id,
        label_name=label_name,
        archive=any(parsed.archive for parsed in actions),
        never_spam=any(parsed.never_spam for parsed in actions),
        star=any(parsed.star for parsed in actions),
        mark_read=any(parsed.mark_read for parsed in actions),
        mark_important=any(parsed.mark_important for parsed in actions),
        never_important=any(parsed.never_important for parsed in actions),
        forward_tos=frozenset(
            parsed.forward_to for parsed in actions if parsed.forward_to is not None
        ),
    ), None


def _is_covered(
    parsed: _MemberAction, cover: _Cover, label_names: dict[str, str]
) -> str | None:
    """Why a straggler is NOT covered by its domain filter, else None.

    Covered means everything the straggler does, the domain filter
    already does for every message from the domain (Gmail applies
    all matching filters, so the domain filter was already acting
    on this sender's mail). A label the cover lacks, or any flag
    the cover lacks, keeps the straggler.
    """
    for label_id in parsed.label_ids:
        name = label_names.get(label_id)
        if name is None:
            return f"unresolved label id {label_id}"
        if _normalize_label_name(name) not in cover.label_keys:
            return f"different label {name}"
    if parsed.archive and not cover.archive:
        return "domain filter does not archive"
    if parsed.never_spam and not cover.never_spam:
        return "domain filter has no neverSpam"
    if parsed.star and not cover.star:
        return "domain filter does not star"
    if parsed.mark_read and not cover.mark_read:
        return "domain filter does not mark-read"
    if parsed.mark_important and not cover.mark_important:
        return "domain filter does not mark important"
    if parsed.never_important and not cover.never_important:
        return "domain filter does not never-mark-important"
    if parsed.forward_to is not None and parsed.forward_to not in cover.forward_tos:
        return f"domain filter does not forward to {parsed.forward_to}"
    return None


@dataclass(frozen=True)
class _Member:
    """One grouped member: its (live or matched) ID, address, action."""

    # The live filter ID in live mode, the matched live ID in XML
    # mode, or "" when the XML member was not seen live.
    filter_id: str
    from_address: str
    parsed: _MemberAction


@dataclass(frozen=True)
class ConsolidateDomain:
    """One domain's consolidation: its members and its replacement."""

    domain: str
    members: tuple[MemberFilter, ...] = ()
    # The agreed label's live ID and display name, or None when no
    # member carries a label. For a cleanup row this is the domain
    # filter's label (the cover), not a replacement.
    label_id: str | None = None
    label_name: str | None = None
    archive: bool = False
    never_spam: bool = False
    star: bool = False
    mark_read: bool = False
    mark_important: bool = False
    never_important: bool = False
    forward_to: str | None = None
    status: str = "consolidate"
    reason: str = ""
    # The live IDs that will actually be deleted: matched members
    # for a consolidation, matched-and-covered members for a
    # cleanup. Unmatched members (XML mode) and kept stragglers
    # are in ``members`` but never here.
    deletable_ids: frozenset[str] = frozenset()
    # XML-mode members not seen live (filter_id == "").
    unmatched_froms: tuple[str, ...] = ()
    # The covering domain filter, for cleanup rows only.
    cover: _Cover | None = None

    # Members that gain from the replacement, set by the builder:
    # addresses whose filter carries no label (they gain the agreed
    # label) and addresses whose filter has no never-spam (they gain
    # it). Members already carrying the label / never-spam are not
    # gains — they keep what they had.
    gains_label_froms: tuple[str, ...] = ()
    gains_never_spam_froms: tuple[str, ...] = ()

    @property
    def gains(self) -> list[str]:
        """Which members gain the label and/or never-spam, in words."""
        gains: list[str] = []
        for address in self.gains_label_froms:
            gains.append(f"{address} gains label {self.label_name}")
        for address in self.gains_never_spam_froms:
            gains.append(f"{address} gains neverSpam")
        return gains

    @property
    def deletable_members(self) -> tuple[MemberFilter, ...]:
        """Members the apply will delete, in group order."""
        return tuple(
            member for member in self.members if member.filter_id in self.deletable_ids
        )

    def signature(self) -> tuple[Any, ...]:
        """The identity an apply compares against a fresh plan.

        Status, membership (live IDs + addresses) and every part
        of the replacement action — or, for a cleanup row, the
        covering domain filter: a domain whose membership, actions
        or cover changed since the plan has a different signature
        and is skipped whole.
        """
        return (
            self.status,
            self.domain,
            frozenset((m.filter_id, m.from_address) for m in self.members),
            self.label_id,
            self.archive,
            self.never_spam,
            self.star,
            self.mark_read,
            self.mark_important,
            self.never_important,
            self.forward_to,
            self.cover,
        )

    def replacement_body(self) -> dict[str, Any]:
        """The API create body for this domain's replacement filter."""
        add: list[str] = []
        if self.label_id is not None:
            add.append(self.label_id)
        if self.star:
            add.append("STARRED")
        if self.mark_important:
            add.append("IMPORTANT")
        remove: list[str] = []
        if self.archive:
            remove.append("INBOX")
        if self.never_spam:
            remove.append("SPAM")
        if self.mark_read:
            remove.append("UNREAD")
        if self.never_important:
            remove.append("IMPORTANT")
        action: dict[str, Any] = {}
        if add:
            action["addLabelIds"] = add
        if remove:
            action["removeLabelIds"] = remove
        if self.forward_to is not None:
            action["forwardTo"] = self.forward_to
        return {"criteria": {"from": self.domain}, "action": action}


def _skipped_domain(
    domain: str, members: tuple[MemberFilter, ...], reason: str
) -> ConsolidateDomain:
    """A domain's skip row: same members, no replacement."""
    return ConsolidateDomain(
        domain=domain, members=members, status="skip", reason=reason
    )


@dataclass
class ConsolidatePlan:
    """The full consolidation plan, computed from live and/or XML data."""

    domains: list[ConsolidateDomain] = field(default_factory=list)
    # Filters that do not participate, with the reason each was left
    # out: (filter id, criteria description, reason).
    untouched: list[tuple[str, str, str]] = field(default_factory=list)
    # Filters the stabilized list actually saw (the plan's coverage).
    seen_filters: int = 0
    list_calls: int = 0
    stabilized: bool = False
    # XML mode: the export the plan was grouped from.
    xml_path: Path | None = None
    xml_sha256: str | None = None
    xml_filters: int = 0
    xml_skipped: int = 0
    # Live filters whose from-address appears nowhere in the XML
    # roster (new since the export, or the export stale).
    live_not_in_xml: int = 0

    @property
    def consolidatable(self) -> list[ConsolidateDomain]:
        """Domains the plan will consolidate, in domain order."""
        return [d for d in self.domains if d.status == "consolidate"]

    @property
    def cleanup_domains(self) -> list[ConsolidateDomain]:
        """Domains the plan will clean up (deletes only), in order."""
        return [d for d in self.domains if d.status == "cleanup"]

    @property
    def actionable(self) -> list[ConsolidateDomain]:
        """Domains the apply acts on (consolidate + cleanup), in order."""
        return [d for d in self.domains if d.status in ("consolidate", "cleanup")]

    @property
    def blocked(self) -> list[ConsolidateDomain]:
        """Domains skipped whole, in domain order."""
        return [d for d in self.domains if d.status == "skip"]

    @property
    def unmatched_members(self) -> int:
        """Actionable members with no live filter ID (XML mode)."""
        return sum(
            1
            for domain in self.actionable
            for member in domain.members
            if not member.filter_id
        )

    @property
    def matched_members(self) -> int:
        """Actionable members paired with a live filter ID."""
        return sum(
            1
            for domain in self.actionable
            for member in domain.members
            if member.filter_id
        )

    @property
    def deletes(self) -> int:
        """Old filters the apply will delete (consolidate + cleanup)."""
        return sum(len(d.deletable_members) for d in self.actionable)

    @property
    def creates(self) -> int:
        """Replacement filters the apply will create."""
        return len(self.consolidatable)

    @property
    def net_filters(self) -> int:
        """Filter-count change from the apply (negative: fewer)."""
        return self.creates - self.deletes

    @property
    def estimated_apply_units(self) -> int:
        """Quota units the apply will book, from the plan counts.

        The apply re-lists live and recomputes the plan (the same
        stabilized loop, estimated at the plan's call count, plus
        one labels.list), then one delete per old filter (5 each),
        one create per replacement (5 each), and one verification
        get per replacement (5 each). The plan itself already spent
        its own list loop plus one labels.list; those are not in
        this number. Re-parsing the XML costs nothing.
        """
        return (
            self.list_calls + 1 + 5 * self.deletes + 5 * self.creates + 5 * self.creates
        )


def _label_lookups(
    labels: list[dict[str, Any]],
) -> tuple[
    dict[str, str],
    set[str],
    Callable[[str], str | None],
]:
    """Label lookups from one ``labels.list`` response.

    Returns ``(label_names, user_label_ids, resolve)``: id -> name,
    the non-system label IDs, and a name -> ID resolver that
    prefers an exact name match and falls back to a unique
    normalized match (the merge's key). An ambiguous normalized
    match resolves to None — the caller blocks the domain rather
    than guessing which label was meant.
    """
    label_names = {
        str(label.get("id", "")): str(label.get("name", ""))
        for label in labels
        if label.get("id")
    }
    user_label_ids = {
        str(label.get("id", ""))
        for label in labels
        if str(label.get("type", "")) != "system" and label.get("id")
    }
    exact: dict[str, str] = {}
    normalized: dict[str, list[str]] = {}
    for label in labels:
        if str(label.get("type", "")) == "system" or not label.get("id"):
            continue
        name = str(label.get("name", ""))
        exact[name] = str(label["id"])
        normalized.setdefault(_normalize_label_name(name), []).append(str(label["id"]))

    def resolve(name: str) -> str | None:
        if name in exact:
            return exact[name]
        ids = normalized.get(_normalize_label_name(name), [])
        if len(ids) == 1:
            return ids[0]
        return None

    return label_names, user_label_ids, resolve


def _translate_xml_action(
    action: dict[str, Any], resolve: Callable[[str], str | None]
) -> tuple[dict[str, Any], str | None]:
    """Translate an XML action's label names to live label IDs.

    The XML export stores label *names* in ``addLabelIds``; the
    API (and ``_parse_action``) needs IDs. System labels pass
    through unchanged. Returns ``(translated, None)`` or
    ``({}, reason)`` when a name does not resolve to a live label —
    the caller blocks the domain rather than guessing.
    """
    translated = dict(action)
    new_add: list[str] = []
    for entry in action.get("addLabelIds") or []:
        entry = str(entry)
        if (
            entry in _ADD_SYSTEM_OK
            or entry in _ADD_SYSTEM_REFUSED
            or entry.startswith("CATEGORY_")
        ):
            new_add.append(entry)
            continue
        label_id = resolve(entry)
        if label_id is None:
            return {}, f"label {entry!r} does not resolve to a live label"
        new_add.append(label_id)
    if new_add:
        translated["addLabelIds"] = new_add
    else:
        translated.pop("addLabelIds", None)
    return translated, None


@dataclass(frozen=True)
class _Candidate:
    """One filter from the grouping source, action already parsed."""

    # The live ID in live mode, the XML ``imported-XXXX`` ID in XML
    # mode (replaced by the matched live ID during grouping).
    entry_id: str
    from_value: str | None
    criteria: dict[str, Any]
    parsed: _MemberAction


def _describe_criteria(criteria: dict[str, Any]) -> str:
    """A short ``key=value, ...`` description of a filter's criteria."""
    if not criteria:
        return "(no criteria)"
    return ", ".join(f"{key}={criteria[key]}" for key in sorted(criteria))


def _build_domain(
    domain: str,
    members: tuple[_Member, ...],
    label_names: dict[str, str],
) -> ConsolidateDomain:
    """Assemble one domain's consolidation row: agreement, then union."""
    # Label agreement: the distinct normalized values across members
    # (a member without a label contributes none — absence is not a
    # value). A member's label ID the labels list does not know is
    # unresolvable, so the domain waits rather than guessing.
    by_normalized: dict[str, tuple[str, str]] = {}
    for member in members:
        for member_label_id in member.parsed.label_ids:
            name = label_names.get(member_label_id)
            if name is None:
                return _skipped_domain(
                    domain,
                    tuple(MemberFilter(m.filter_id, m.from_address) for m in members),
                    f"unresolved label id {member_label_id}",
                )
            key = _normalize_label_name(name)
            if key not in by_normalized:
                by_normalized[key] = (member_label_id, name)
    if len(by_normalized) > 1:
        values = ", ".join(sorted({name for _label_id, name in by_normalized.values()}))
        return _skipped_domain(
            domain,
            tuple(MemberFilter(m.filter_id, m.from_address) for m in members),
            f"label-conflict: {values}",
        )
    label_id: str | None = None
    label_name: str | None = None
    if by_normalized:
        label_id, label_name = next(iter(by_normalized.values()))

    def _differs(field: str) -> bool:
        values = {getattr(member.parsed, field) for member in members}
        return len(values) > 1

    # Every action but never-spam must agree across members: a
    # difference blocks the domain instead of being unioned away.
    member_filters = tuple(MemberFilter(m.filter_id, m.from_address) for m in members)
    for attr, reason in (
        ("archive", "archive differs across members"),
        ("star", "star differs across members"),
        ("mark_read", "mark-read differs across members"),
        ("mark_important", "mark-important differs across members"),
        ("never_important", "never-important differs across members"),
        ("forward_to", "forwarding differs across members"),
    ):
        if _differs(attr):
            return _skipped_domain(domain, member_filters, reason)
    first = members[0].parsed
    replacement = ConsolidateDomain(
        domain=domain,
        members=member_filters,
        label_id=label_id,
        label_name=label_name,
        archive=first.archive,
        never_spam=any(member.parsed.never_spam for member in members),
        star=first.star,
        mark_read=first.mark_read,
        mark_important=first.mark_important,
        never_important=first.never_important,
        forward_to=first.forward_to,
        deletable_ids=frozenset(
            member.filter_id for member in members if member.filter_id
        ),
        unmatched_froms=tuple(
            member.from_address for member in members if not member.filter_id
        ),
        gains_label_froms=tuple(
            member.from_address
            for member in members
            if label_name is not None and not member.parsed.label_ids
        ),
        gains_never_spam_froms=tuple(
            member.from_address
            for member in members
            if any(m.parsed.never_spam for m in members)
            and not member.parsed.never_spam
        ),
    )
    if not replacement.replacement_body()["action"]:
        return _skipped_domain(
            domain, member_filters, "replacement would have no action"
        )
    return replacement


def _cleanup_domain(
    domain: str,
    members: tuple[_Member, ...],
    cover: _Cover,
    label_names: dict[str, str],
) -> ConsolidateDomain:
    """Assemble one domain's cleanup row: covered stragglers delete.

    Each straggler is judged alone — a covered one deletes, one
    the cover lacks (a different label, a flag the domain filter
    does not carry, an unparseable action, or no live match) is
    kept with its reason in the row. When nothing is deletable the
    domain is a skip, not an empty cleanup.
    """
    member_filters = tuple(MemberFilter(m.filter_id, m.from_address) for m in members)
    deletable: list[_Member] = []
    kept: list[str] = []
    for member in members:
        if member.parsed.unknown is not None:
            kept.append(f"{member.from_address} ({member.parsed.unknown})")
            continue
        if member.parsed.unrepresentable is not None:
            kept.append(f"{member.from_address} ({member.parsed.unrepresentable})")
            continue
        reason = _is_covered(member.parsed, cover, label_names)
        if reason is not None:
            kept.append(f"{member.from_address} ({reason})")
            continue
        if not member.filter_id:
            kept.append(f"{member.from_address} (not seen live)")
            continue
        deletable.append(member)
    if not deletable:
        return _skipped_domain(
            domain,
            member_filters,
            "domain filter exists; straggler(s) kept: " + "; ".join(kept)
            if kept
            else "domain filter exists; nothing to delete",
        )
    return ConsolidateDomain(
        domain=domain,
        members=member_filters,
        label_id=cover.label_id,
        label_name=cover.label_name,
        archive=cover.archive,
        never_spam=cover.never_spam,
        star=cover.star,
        mark_read=cover.mark_read,
        mark_important=cover.mark_important,
        never_important=cover.never_important,
        forward_to=cover.forward_to_single,
        status="cleanup",
        reason="; ".join(kept),
        deletable_ids=frozenset(member.filter_id for member in deletable),
        unmatched_froms=tuple(
            member.from_address for member in members if not member.filter_id
        ),
        cover=cover,
    )


def _group_entries(
    candidates: list[_Candidate],
    label_names: dict[str, str],
    covers: dict[str, _Cover | str],
    match: Callable[[str, tuple[Any, ...]], str | None] | None,
) -> tuple[list[ConsolidateDomain], list[tuple[str, str, str]]]:
    """Group candidates by domain into consolidate/cleanup/skip rows.

    ``covers`` maps a domain to its existing domain filter's cover
    (or an error string when that cover cannot be understood).
    ``match`` pairs an XML member with a live filter ID by
    (from-address, action signature), or None in live mode, where
    a candidate's ID already is its live ID. Bare-domain entries
    are untouched here — they fed ``covers`` before this call.
    """
    untouched: list[tuple[str, str, str]] = []
    by_domain: dict[str, list[_Candidate]] = {}
    for candidate in candidates:
        if set(candidate.criteria) != {"from"} or candidate.from_value is None:
            extra = sorted(set(candidate.criteria) - {"from"})
            reason = (
                "no from criteria"
                if candidate.from_value is None
                else f"extra criteria: {', '.join(extra)}"
            )
            untouched.append(
                (candidate.entry_id, _describe_criteria(candidate.criteria), reason)
            )
            continue
        if not _is_single_address(candidate.from_value):
            untouched.append(
                (
                    candidate.entry_id,
                    _describe_criteria(candidate.criteria),
                    "not a single-address from",
                )
            )
            continue
        domain = candidate.from_value.rsplit("@", 1)[1].lower()
        by_domain.setdefault(domain, []).append(candidate)
    domains: list[ConsolidateDomain] = []
    for domain in sorted(by_domain):
        members: list[_Member] = []
        for candidate in by_domain[domain]:
            live_id = candidate.entry_id
            if match is not None:
                live_id = (
                    match(
                        candidate.from_value or "", _action_signature(candidate.parsed)
                    )
                    or ""
                )
            members.append(
                _Member(
                    filter_id=live_id,
                    from_address=candidate.from_value or "",
                    parsed=candidate.parsed,
                )
            )
        member_tuple = tuple(members)
        cover = covers.get(domain)
        if cover is not None:
            if isinstance(cover, str):
                domains.append(
                    _skipped_domain(
                        domain,
                        tuple(
                            MemberFilter(m.filter_id, m.from_address)
                            for m in member_tuple
                        ),
                        cover,
                    )
                )
            else:
                domains.append(
                    _cleanup_domain(domain, member_tuple, cover, label_names)
                )
            continue
        if len(member_tuple) == 1:
            domains.append(
                _skipped_domain(
                    domain,
                    tuple(
                        MemberFilter(m.filter_id, m.from_address) for m in member_tuple
                    ),
                    "single filter — nothing to consolidate",
                )
            )
            continue
        blocked: str | None = None
        for member in member_tuple:
            if member.parsed.unrepresentable is not None:
                blocked = f"{member.from_address}: {member.parsed.unrepresentable}"
                break
            if member.parsed.unknown is not None:
                blocked = f"{member.from_address}: {member.parsed.unknown}"
                break
        if blocked is not None:
            domains.append(
                _skipped_domain(
                    domain,
                    tuple(
                        MemberFilter(m.filter_id, m.from_address) for m in member_tuple
                    ),
                    blocked,
                )
            )
            continue
        domains.append(_build_domain(domain, member_tuple, label_names))
    domains.sort(key=lambda item: item.domain)
    untouched.sort(key=lambda item: item[0])
    return domains, untouched


def _covers_from_parsed(
    bare: dict[str, list[_MemberAction]], label_names: dict[str, str]
) -> dict[str, _Cover | str]:
    """Covers for domains with a bare-domain filter, or error strings."""
    covers: dict[str, _Cover | str] = {}
    for domain, actions in bare.items():
        cover, error = _covering_action(actions, label_names)
        if error is not None:
            covers[domain] = error
        elif cover is not None:
            covers[domain] = cover
    return covers


def _live_match_index(
    live_filters: list[dict[str, Any]], user_label_ids: set[str]
) -> tuple[
    dict[tuple[str, tuple[Any, ...]], list[str]],
    dict[str, list[_MemberAction]],
]:
    """Index eligible live filters for XML-member matching.

    Returns ``(index, bare)``: ``index`` maps (from-address exact,
    action signature) to live filter IDs in list order (a bucket
    pairs 1:1, in order, so true duplicates pair correctly), and
    ``bare`` maps a domain to its bare-domain filters' parsed
    actions. Live filters with extra criteria, a non-single
    from-address, or an unparseable action never enter the index —
    they cannot pair with an XML member.
    """
    index: dict[tuple[str, tuple[Any, ...]], list[str]] = {}
    bare: dict[str, list[_MemberAction]] = {}
    for entry in live_filters:
        filter_id = str(entry.get("id", ""))
        if not filter_id:
            continue
        criteria = entry.get("criteria")
        if not isinstance(criteria, dict) or set(criteria) != {"from"}:
            continue
        from_value = criteria.get("from")
        if not isinstance(from_value, str):
            continue
        action = entry.get("action")
        parsed = _parse_action(
            action if isinstance(action, dict) else {}, user_label_ids
        )
        if "@" not in from_value:
            bare.setdefault(from_value.strip().lower(), []).append(parsed)
            continue
        if not _is_single_address(from_value):
            continue
        if parsed.unknown is not None or parsed.unrepresentable is not None:
            continue
        key = (from_value, _action_signature(parsed))
        index.setdefault(key, []).append(filter_id)
    return index, bare


def build_consolidate_plan(
    service: GmailService,
    settings: Any | None = None,
    xml_path: Path | None = None,
) -> ConsolidatePlan:
    """Compute the filter-consolidation plan.

    Without ``xml_path`` the plan is computed from the live
    account, as in 2.66.0: the stabilized filters list plus one
    labels.list. With ``xml_path`` the plan is grouped from a
    fresh web-UI filter export (the complete roster) and each
    member is matched to a live filter ID for the deletes; the
    live list is still read (stabilized) for those IDs and for
    coverage reporting. Nothing here writes anything.
    """
    labels = list_labels(service, settings)
    label_names, user_label_ids, resolve = _label_lookups(labels)
    live_filters, list_calls, stabilized = list_filters_stabilized(
        service,
        settings,
        max_calls=_LIST_CALLS_CAP,
        stable_rounds=_STABLE_ROUNDS,
    )
    if xml_path is not None:
        return _build_plan_from_xml(
            service,
            settings,
            xml_path,
            label_names,
            user_label_ids,
            resolve,
            live_filters,
            list_calls,
            stabilized,
        )
    candidates: list[_Candidate] = []
    for entry in live_filters:
        criteria = entry.get("criteria")
        if not isinstance(criteria, dict):
            criteria = {}
        action = entry.get("action")
        if not isinstance(action, dict):
            action = {}
        from_value = criteria.get("from")
        candidates.append(
            _Candidate(
                entry_id=str(entry.get("id", "")),
                from_value=from_value if isinstance(from_value, str) else None,
                criteria=criteria,
                parsed=_parse_action(action, user_label_ids),
            )
        )
    bare: dict[str, list[_MemberAction]] = {}
    for candidate in candidates:
        if (
            set(candidate.criteria) == {"from"}
            and isinstance(candidate.from_value, str)
            and "@" not in candidate.from_value
        ):
            bare.setdefault(candidate.from_value.strip().lower(), []).append(
                candidate.parsed
            )
    covers = _covers_from_parsed(bare, label_names)
    domains, untouched = _group_entries(candidates, label_names, covers, None)
    plan = ConsolidatePlan(
        domains=domains,
        untouched=untouched,
        seen_filters=len(live_filters),
        list_calls=list_calls,
        stabilized=stabilized,
    )
    logger.info(
        "Filter consolidation plan: %d filter(s) seen in %d list call(s) "
        "(stabilized: %s), %d domain(s) to consolidate (%d filter(s) -> "
        "%d), %d domain(s) to clean up (%d straggler(s)), %d domain(s) "
        "blocked, %d filter(s) untouched",
        plan.seen_filters,
        plan.list_calls,
        plan.stabilized,
        len(plan.consolidatable),
        sum(len(d.deletable_members) for d in plan.consolidatable),
        plan.creates,
        len(plan.cleanup_domains),
        sum(len(d.deletable_members) for d in plan.cleanup_domains),
        len(plan.blocked),
        len(plan.untouched),
    )
    return plan


def _build_plan_from_xml(
    service: GmailService,
    settings: Any | None,
    xml_path: Path,
    label_names: dict[str, str],
    user_label_ids: set[str],
    resolve: Callable[[str], str | None],
    live_filters: list[dict[str, Any]],
    list_calls: int,
    stabilized: bool,
) -> ConsolidatePlan:
    """Group the consolidation plan from a web-UI filter export.

    The XML is the grouping source; the live list supplies filter
    IDs (matched by from-address plus action signature) and the
    coverage counts. Raises ``ValueError`` for a file that is not
    a Gmail filter XML export, ``OSError`` when it cannot be read.
    """
    raw = xml_path.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    xml_entries, xml_skipped = parse_web_ui_filters_xml(raw.decode("utf-8"))
    candidates: list[_Candidate] = []
    for entry in xml_entries:
        action = entry.get("action")
        if not isinstance(action, dict):
            action = {}
        translated, error = _translate_xml_action(action, resolve)
        parsed = (
            _MemberAction(unknown=error)
            if error is not None
            else _parse_action(translated, user_label_ids)
        )
        criteria = entry.get("criteria")
        if not isinstance(criteria, dict):
            criteria = {}
        from_value = criteria.get("from")
        candidates.append(
            _Candidate(
                entry_id=str(entry.get("id", "")),
                from_value=from_value if isinstance(from_value, str) else None,
                criteria=criteria,
                parsed=parsed,
            )
        )
    live_index, live_bare = _live_match_index(live_filters, user_label_ids)

    def match(from_address: str, signature: tuple[Any, ...]) -> str | None:
        bucket = live_index.get((from_address, signature))
        if not bucket:
            return None
        return bucket.pop(0)

    xml_bare: dict[str, list[_MemberAction]] = {}
    for candidate in candidates:
        if (
            set(candidate.criteria) == {"from"}
            and isinstance(candidate.from_value, str)
            and "@" not in candidate.from_value
        ):
            xml_bare.setdefault(candidate.from_value.strip().lower(), []).append(
                candidate.parsed
            )
    covers = _covers_from_parsed(xml_bare, label_names)
    # A bare-domain filter seen live is authoritative for what
    # covers the domain now; the XML one only stands in when the
    # partial live list never showed it.
    for domain, actions in live_bare.items():
        cover, error = _covering_action(actions, label_names)
        if error is not None:
            covers[domain] = error
        elif cover is not None:
            covers[domain] = cover
    domains, untouched = _group_entries(candidates, label_names, covers, match)
    xml_froms = {
        candidate.from_value.casefold()
        for candidate in candidates
        if candidate.from_value
    }
    live_not_in_xml = 0
    for entry in live_filters:
        criteria = entry.get("criteria")
        if not isinstance(criteria, dict):
            continue
        from_value = criteria.get("from")
        if isinstance(from_value, str) and from_value.casefold() not in xml_froms:
            live_not_in_xml += 1
    plan = ConsolidatePlan(
        domains=domains,
        untouched=untouched,
        seen_filters=len(live_filters),
        list_calls=list_calls,
        stabilized=stabilized,
        xml_path=xml_path,
        xml_sha256=sha256,
        xml_filters=len(xml_entries),
        xml_skipped=len(xml_skipped),
        live_not_in_xml=live_not_in_xml,
    )
    logger.info(
        "Filter consolidation plan from XML %s (sha256 %s): %d filter(s) "
        "in the export (%d skipped), %d live filter(s) seen in %d list "
        "call(s) (stabilized: %s), %d live filter(s) not in the XML "
        "roster, %d domain(s) to consolidate (%d filter(s) -> %d), %d "
        "domain(s) to clean up (%d straggler(s)), %d domain(s) blocked, "
        "%d member(s) unmatched, %d filter(s) untouched",
        xml_path,
        sha256,
        plan.xml_filters,
        plan.xml_skipped,
        plan.seen_filters,
        plan.list_calls,
        plan.stabilized,
        plan.live_not_in_xml,
        len(plan.consolidatable),
        sum(len(d.deletable_members) for d in plan.consolidatable),
        plan.creates,
        len(plan.cleanup_domains),
        sum(len(d.deletable_members) for d in plan.cleanup_domains),
        len(plan.blocked),
        plan.unmatched_members,
        len(plan.untouched),
    )
    return plan


def consolidate_plan_summary(plan: ConsolidatePlan) -> list[str]:
    """The plan as printable lines (no API calls beyond the build)."""
    if plan.xml_path is not None:
        lines = [
            f"Filter consolidation plan (from the XML export {plan.xml_path}):",
            f"  XML export: {plan.xml_filters:,} filter(s) parsed "
            f"({plan.xml_skipped} skipped), sha256 "
            f"{(plan.xml_sha256 or '')[:16]}…",
            f"  live list: {plan.seen_filters:,} filter(s) seen in "
            f"{plan.list_calls} list call(s), "
            f"stabilized: "
            f"{'yes' if plan.stabilized else 'no — some filters may be unseen'}",
            f"  matched: {plan.matched_members} member(s), unmatched "
            f"(not seen live): {plan.unmatched_members}",
            f"  live filters not in the XML roster: {plan.live_not_in_xml}",
        ]
        total = plan.xml_filters + plan.live_not_in_xml + plan.net_filters
    else:
        lines = [
            "Filter consolidation plan (from the live filter list):",
            f"  live list: {plan.seen_filters:,} filter(s) seen in "
            f"{plan.list_calls} list call(s), "
            f"stabilized: "
            f"{'yes' if plan.stabilized else 'no — some filters may be unseen'}",
        ]
        total = plan.seen_filters + plan.net_filters
    if not plan.domains and not plan.untouched:
        return lines + ["  no filters found."]
    if plan.consolidatable:
        lines.append(
            f"  {len(plan.consolidatable)} domain(s) to consolidate: "
            f"{sum(len(d.deletable_members) for d in plan.consolidatable):,} "
            f"filter(s) -> {plan.creates} replacement(s) "
            f"(net {plan.net_filters:+,}, "
            f"{total:,} total)"
        )
        for domain in plan.consolidatable:
            label = domain.label_name or "(no label)"
            actions = [f"label {label}"]
            if domain.archive:
                actions.append("archive")
            if domain.never_spam:
                actions.append("neverSpam")
            if domain.star:
                actions.append("star")
            if domain.mark_read:
                actions.append("mark-read")
            if domain.forward_to is not None:
                actions.append(f"forward to {domain.forward_to}")
            lines.append(
                f"    {domain.domain}: {len(domain.members)} filter(s) -> "
                f"from={domain.domain}, {', '.join(actions)}"
            )
            for gain in domain.gains:
                lines.append(f"      {gain}")
            if domain.unmatched_froms:
                lines.append(
                    "      not seen live: " + "; ".join(domain.unmatched_froms)
                )
    if plan.cleanup_domains:
        lines.append(
            f"  {len(plan.cleanup_domains)} domain(s) to clean up: "
            f"{sum(len(d.deletable_members) for d in plan.cleanup_domains)} "
            f"straggler filter(s) -> 0 (deletes only)"
        )
        for domain in plan.cleanup_domains:
            lines.append(
                f"    {domain.domain}: {len(domain.deletable_members)} "
                f"straggler(s) deleted"
            )
            if domain.reason:
                lines.append(f"      kept: {domain.reason}")
            if domain.unmatched_froms:
                lines.append(
                    "      not seen live: " + "; ".join(domain.unmatched_froms)
                )
    if plan.blocked:
        lines.append(f"  {len(plan.blocked)} domain(s) blocked:")
        for domain in plan.blocked:
            lines.append(f"    {domain.domain}: {domain.reason}")
    if plan.untouched:
        lines.append(
            f"  {len(plan.untouched)} filter(s) untouched "
            "(not a single-address from, or extra criteria):"
        )
        for filter_id, description, reason in plan.untouched[:20]:
            lines.append(f"    {filter_id}: {description} — {reason}")
        if len(plan.untouched) > 20:
            lines.append(f"    ... and {len(plan.untouched) - 20} more")
    lines.append(
        f"  estimated apply cost: {plan.estimated_apply_units:,} quota "
        f"units ({plan.list_calls} re-list call(s), 1 labels.list, "
        f"{plan.deletes} delete(s), {plan.creates} create(s), "
        f"{plan.creates} verification get(s))"
    )
    lines.append(
        "  Created filters apply to new mail only; existing mail is "
        "already labelled by the earlier relabel."
    )
    return lines


def write_consolidate_plan_csv(plan: ConsolidatePlan, path: Path) -> Path:
    """Write the plan to a CSV for review before an apply.

    One row per domain (consolidate, cleanup or skip), in domain
    order. Columns are ``domain``, ``replacement_from``, ``label``,
    ``archive``, ``never_spam``, ``members``, ``member_froms``,
    ``gains``, ``unmatched``, ``status``, ``reason``,
    ``deletes_planned``, ``creates_planned``. ``members`` is the
    group size; ``deletes_planned`` counts only the members that
    will actually be deleted (matched live IDs for a
    consolidation, matched-and-covered stragglers for a cleanup);
    ``unmatched`` lists XML-mode members with no live match.
    Untouched filters are not rows; they are named in the printed
    summary. The parent directory is created when needed. Returns
    the path written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "domain",
                "replacement_from",
                "label",
                "archive",
                "never_spam",
                "members",
                "member_froms",
                "gains",
                "unmatched",
                "status",
                "reason",
                "deletes_planned",
                "creates_planned",
            ],
        )
        writer.writeheader()
        for domain in plan.domains:
            actionable = domain.status in ("consolidate", "cleanup")
            writer.writerow(
                {
                    "domain": domain.domain,
                    "replacement_from": domain.domain
                    if domain.status == "consolidate"
                    else "",
                    "label": domain.label_name or "" if actionable else "",
                    "archive": str(domain.archive).lower() if actionable else "",
                    "never_spam": str(domain.never_spam).lower() if actionable else "",
                    "members": len(domain.members),
                    "member_froms": "; ".join(
                        sorted(m.from_address for m in domain.members)
                    ),
                    "gains": "; ".join(domain.gains)
                    if domain.status == "consolidate"
                    else "",
                    "unmatched": "; ".join(domain.unmatched_froms),
                    "status": domain.status,
                    "reason": domain.reason,
                    "deletes_planned": len(domain.deletable_members)
                    if actionable
                    else 0,
                    "creates_planned": 1 if domain.status == "consolidate" else 0,
                }
            )
    return path


@dataclass
class ConsolidateResult:
    """What an apply run did (and what it skipped or failed)."""

    created: list[str] = field(default_factory=list)
    deleted: int = 0
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    # The subset of ``failed`` where the replacement create itself
    # failed (so the domain's old filters are deleted with no
    # replacement yet) — as opposed to a verification failure,
    # where the replacement exists but was not confirmed.
    create_failed: list[str] = field(default_factory=list)


def _matches_replacement(fetched: dict[str, Any], body: dict[str, Any]) -> bool:
    """True when a fetched filter is the replacement *body* asks for."""
    criteria = fetched.get("criteria")
    if not isinstance(criteria, dict):
        return False
    if criteria.get("from") != body["criteria"]["from"]:
        return False
    action = fetched.get("action")
    if not isinstance(action, dict):
        return False
    wanted = body["action"]
    for key in ("addLabelIds", "removeLabelIds"):
        if set(action.get(key) or []) != set(wanted.get(key) or []):
            return False
    return (action.get("forwardTo") or None) == (wanted.get("forwardTo") or None)


def _delete_member(
    service: GmailService,
    member: MemberFilter,
    settings: Any | None,
    result: ConsolidateResult,
) -> None:
    """Delete one member filter, recording skips; abort on other errors."""
    if "@" not in member.from_address or not member.filter_id:
        # Defensive: a delete is matched by exact old from-address
        # + live ID, never by domain — a bare-domain member, or one
        # with no live ID, must never be deleted here.
        note = (
            f"{member.from_address} ({member.filter_id}): not a "
            "single-address filter with a live ID, skipped"
        )
        logger.warning("Skipped filter consolidation: %s", note)
        result.skipped.append(note)
        return
    try:
        delete_filter(service, member.filter_id, settings)
    except HttpError as exc:
        status = _skippable_status(exc)
        if status is None:
            raise
        note = f"delete: HTTP {status}: {member.from_address} ({member.filter_id})"
        logger.warning("Skipped filter consolidation: %s", note)
        result.skipped.append(note)
        return
    result.deleted += 1


def apply_consolidate_plan(
    service: GmailService,
    plan: ConsolidatePlan,
    settings: Any | None = None,
) -> ConsolidateResult:
    """Execute *plan* against the live account; return a summary.

    The live filters are re-listed and the plan recomputed (from
    the same XML file when the plan came from one — the apply
    re-reads it, so pass the same file), and a domain is acted on
    only if it is still present with the same membership and the
    same replacement action — a domain that gained or lost a
    filter since the plan is skipped whole, not consolidated
    partway. Then per domain, in order: for a consolidation,
    delete that domain's old filters by live ID, create the
    replacement, and verify it exists live before moving to the
    next domain; for a cleanup, delete only the covered
    stragglers. A single delete Gmail refuses with HTTP 400 or
    404 is skipped with a note and the run continues; a create
    that fails is reported and the run continues with the next
    domain (that domain's old filters stay deleted — its mail
    still arrives, in the inbox unlabeled, until a replacement
    is created). Anything else still aborts the run. Every domain
    logs its own progress line as it runs, so a long apply never
    sits silent.
    """
    if plan.xml_path is not None:
        logger.info(
            "Applying filter consolidation from XML %s (sha256 %s)",
            plan.xml_path,
            plan.xml_sha256,
        )
    result = ConsolidateResult()
    fresh = build_consolidate_plan(service, settings, xml_path=plan.xml_path)
    fresh_by_domain = {domain.domain: domain for domain in fresh.domains}
    for domain in plan.actionable:
        fresh_domain = fresh_by_domain.get(domain.domain)
        if (
            fresh_domain is None
            or fresh_domain.status != domain.status
            or fresh_domain.signature() != domain.signature()
        ):
            note = (
                f"{domain.domain}: no longer matches the plan, "
                "skipped — re-run to re-plan it"
            )
            logger.warning("Skipped filter consolidation: %s", note)
            result.skipped.append(note)
            continue
        if domain.status == "cleanup":
            started = time.monotonic()
            typer.echo(
                f"Cleaning up {domain.domain} "
                f"({len(fresh_domain.deletable_members)} straggler(s))...",
                err=True,
            )
            for member in fresh_domain.deletable_members:
                _delete_member(service, member, settings, result)
            logger.info(
                "Cleaned up %s: %d straggler(s) deleted in %.2fs",
                domain.domain,
                len(fresh_domain.deletable_members),
                time.monotonic() - started,
            )
            continue
        started = time.monotonic()
        typer.echo(
            f"Consolidating {domain.domain} ({len(domain.members)} filter(s))...",
            err=True,
        )
        for member in fresh_domain.deletable_members:
            _delete_member(service, member, settings, result)
        body = domain.replacement_body()
        try:
            created = create_filter(service, body, settings)
        except HttpError as exc:
            note = (
                f"create: {exc} for {domain.domain} — its old filters "
                "are already deleted, so mail from "
                f"@{domain.domain} now arrives in the inbox unlabeled "
                "until a replacement is created"
            )
            logger.warning("Failed filter consolidation: %s", note)
            result.failed.append(note)
            result.create_failed.append(note)
            continue
        new_id = created.get("id")
        if not new_id:
            note = (
                f"create: no id returned for {domain.domain} — its old "
                "filters are already deleted, so mail from "
                f"@{domain.domain} now arrives in the inbox unlabeled "
                "until a replacement is created"
            )
            logger.warning("Failed filter consolidation: %s", note)
            result.failed.append(note)
            result.create_failed.append(note)
            continue
        try:
            fetched = get_filter(service, str(new_id), settings)
        except HttpError as exc:
            note = (
                f"verify: {exc} for {domain.domain} (created {new_id}, "
                "unverified — check the live filter list)"
            )
            logger.warning("Failed filter consolidation: %s", note)
            result.failed.append(note)
            continue
        if not _matches_replacement(fetched, body):
            note = (
                f"verify: created filter {new_id} for {domain.domain} "
                "does not match the planned action"
            )
            logger.warning("Failed filter consolidation: %s", note)
            result.failed.append(note)
            continue
        result.created.append(domain.domain)
        logger.info(
            "Consolidated %s: %d filter(s) -> 1 (%s) in %.2fs",
            domain.domain,
            len(domain.members),
            new_id,
            time.monotonic() - started,
        )
    return result


__all__ = [
    "ConsolidateDomain",
    "ConsolidatePlan",
    "ConsolidateResult",
    "MemberFilter",
    "apply_consolidate_plan",
    "build_consolidate_plan",
    "consolidate_plan_summary",
    "write_consolidate_plan_csv",
]
