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
  would widen its match instead of merging duplicates;
* no domain filter for that domain already exists (an untouched
  ``from: <domain>`` filter) — creating a second one would stack
  two domain filters with possibly different actions.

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

The plan is computed from the live account, never from an XML
export: ``filters.list`` (looped until the returned ID set is
identical three calls in a row — the call returns a partial,
growing superset live, so one call is not the list) plus
``labels.list`` (one unit) to resolve label IDs to names for
display and normalized comparison. The Nov 11 XML export this
was estimated from (64 groups / 189 filters, 57 groups / 166
filters consolidatable after the label-agreement exclusion) is
only an estimate; the live plan recomputes it.

Apply is plan-first like every other mutating command: without
``--apply`` the plan prints and nothing changes; ``--plan-output``
writes it; only ``--apply`` executes. The apply re-lists live and
recomputes the plan from scratch, and a domain whose membership
or actions changed since the plan is skipped whole. Then per
domain, in order: delete that domain's old filters by live ID
(skip-and-continue on 400/404), create the replacement, and
verify it exists live (``filters.get`` on the returned ID) before
moving to the next domain. Deletes come before the create in
each domain because the account caps at 1,000 filters and sits
near it — the live count never exceeds its starting value. A
create that fails leaves that domain's old filters deleted; its
mail still arrives, in the inbox unlabeled, until a replacement
is created — the summary says so. Filters the partial list never
showed are never touched: they stay live, still apply, and are
reported as possible stragglers when the list did not stabilize.

API-created filters apply to new mail only. Existing mail is
already labelled by the earlier relabel, so no retro-application
is built. Quota: filters.list 1, labels.list 1, each filter
create/delete/get 5, all through the existing pacer.
"""

from __future__ import annotations

import csv
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import typer
from googleapiclient.errors import HttpError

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


@dataclass(frozen=True)
class ConsolidateDomain:
    """One domain's consolidation: its members and its replacement."""

    domain: str
    members: tuple[MemberFilter, ...] = ()
    # The agreed label's live ID and display name, or None when no
    # member carries a label.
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

    def signature(self) -> tuple[Any, ...]:
        """The identity an apply compares against a fresh plan.

        Membership (live IDs + addresses) and every part of the
        replacement action: a domain whose membership or actions
        changed since the plan has a different signature and is
        skipped whole.
        """
        return (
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
    """The full consolidation plan, computed from the live account."""

    domains: list[ConsolidateDomain] = field(default_factory=list)
    # Filters that do not participate, with the reason each was left
    # out: (filter id, criteria description, reason).
    untouched: list[tuple[str, str, str]] = field(default_factory=list)
    # Filters the stabilized list actually saw (the plan's coverage).
    seen_filters: int = 0
    list_calls: int = 0
    stabilized: bool = False

    @property
    def consolidatable(self) -> list[ConsolidateDomain]:
        """Domains the plan will consolidate, in domain order."""
        return [d for d in self.domains if d.status == "consolidate"]

    @property
    def blocked(self) -> list[ConsolidateDomain]:
        """Domains skipped whole, in domain order."""
        return [d for d in self.domains if d.status == "skip"]

    @property
    def deletes(self) -> int:
        """Old filters the apply will delete."""
        return sum(len(d.members) for d in self.consolidatable)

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
        this number.
        """
        return (
            self.list_calls + 1 + 5 * self.deletes + 5 * self.creates + 5 * self.creates
        )


def _describe_criteria(criteria: dict[str, Any]) -> str:
    """A short ``key=value, ...`` description of a filter's criteria."""
    if not criteria:
        return "(no criteria)"
    return ", ".join(f"{key}={criteria[key]}" for key in sorted(criteria))


def build_consolidate_plan(
    service: GmailService,
    settings: Any | None = None,
) -> ConsolidatePlan:
    """Compute the filter-consolidation plan from the live account.

    Lists the filters until the returned ID set is stable (three
    identical calls in a row, capped at ten calls) and the labels
    once, then groups the eligible single-address from-filters by
    domain. A domain consolidates only when its filters agree on
    one label value after normalization and agree on every action
    except never-spam (which is unioned); anything else is skipped
    whole with a reason, and filters that fail the eligibility
    checks are listed as untouched. Nothing here writes anything.
    """
    filters, list_calls, stabilized = list_filters_stabilized(
        service,
        settings,
        max_calls=_LIST_CALLS_CAP,
        stable_rounds=_STABLE_ROUNDS,
    )
    labels = list_labels(service, settings)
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
    plan = ConsolidatePlan(
        seen_filters=len(filters), list_calls=list_calls, stabilized=stabilized
    )
    # Bare-domain from values already live: a second domain filter
    # for the same domain would stack with possibly different
    # actions, so any domain that already has one is skipped.
    bare_domains: set[str] = set()
    by_domain: dict[str, list[dict[str, Any]]] = {}
    for entry in filters:
        filter_id = str(entry.get("id", ""))
        criteria = entry.get("criteria")
        if not isinstance(criteria, dict):
            criteria = {}
        action = entry.get("action")
        if not isinstance(action, dict):
            action = {}
        from_value = criteria.get("from")
        if set(criteria) != {"from"} or not isinstance(from_value, str):
            reason = (
                "no from criteria"
                if "from" not in criteria
                else f"extra criteria: {', '.join(sorted(set(criteria) - {'from'}))}"
            )
            plan.untouched.append((filter_id, _describe_criteria(criteria), reason))
            continue
        if not _is_single_address(from_value):
            if "@" not in from_value:
                bare_domains.add(from_value.strip().lower())
            plan.untouched.append(
                (filter_id, _describe_criteria(criteria), "not a single-address from")
            )
            continue
        domain = from_value.rsplit("@", 1)[1].lower()
        by_domain.setdefault(domain, []).append(entry)
    for domain in sorted(by_domain):
        entries = by_domain[domain]
        members = tuple(
            MemberFilter(
                filter_id=str(entry.get("id", "")),
                from_address=str(entry["criteria"]["from"]),
            )
            for entry in entries
        )

        if len(members) == 1:
            plan.domains.append(
                _skipped_domain(
                    domain, members, "single filter — nothing to consolidate"
                )
            )
            continue
        if domain in bare_domains:
            plan.domains.append(
                _skipped_domain(
                    domain, members, f"a domain filter for {domain} already exists"
                )
            )
            continue
        actions = []
        for entry in entries:
            raw_action = entry.get("action")
            actions.append(
                _parse_action(
                    raw_action if isinstance(raw_action, dict) else {},
                    user_label_ids,
                )
            )
        for member, parsed in zip(members, actions, strict=True):
            if parsed.unrepresentable is not None:
                plan.domains.append(
                    _skipped_domain(
                        domain,
                        members,
                        f"{member.from_address}: {parsed.unrepresentable}",
                    )
                )
                break
            if parsed.unknown is not None:
                plan.domains.append(
                    _skipped_domain(
                        domain, members, f"{member.from_address}: {parsed.unknown}"
                    )
                )
                break
        else:
            plan.domains.append(_build_domain(domain, members, actions, label_names))
    plan.domains.sort(key=lambda item: item.domain)
    plan.untouched.sort(key=lambda item: item[0])
    logger.info(
        "Filter consolidation plan: %d filter(s) seen in %d list call(s) "
        "(stabilized: %s), %d domain(s) to consolidate (%d filter(s) -> "
        "%d), %d domain(s) blocked, %d filter(s) untouched",
        plan.seen_filters,
        plan.list_calls,
        plan.stabilized,
        len(plan.consolidatable),
        plan.deletes,
        plan.creates,
        len(plan.blocked),
        len(plan.untouched),
    )
    return plan


def _build_domain(
    domain: str,
    members: tuple[MemberFilter, ...],
    actions: list[_MemberAction],
    label_names: dict[str, str],
) -> ConsolidateDomain:
    """Assemble one domain's row: agreement checks, then the union."""
    # Label agreement: the distinct normalized values across members
    # (a member without a label contributes none — absence is not a
    # value). A member's label ID the labels list does not know is
    # unresolvable, so the domain waits rather than guessing.
    by_normalized: dict[str, tuple[str, str]] = {}
    for parsed in actions:
        for member_label_id in parsed.label_ids:
            name = label_names.get(member_label_id)
            if name is None:
                return _skipped_domain(
                    domain, members, f"unresolved label id {member_label_id}"
                )
            key = _normalize_label_name(name)
            if key not in by_normalized:
                by_normalized[key] = (member_label_id, name)
    if len(by_normalized) > 1:
        values = ", ".join(sorted({name for _label_id, name in by_normalized.values()}))
        return _skipped_domain(domain, members, f"label-conflict: {values}")
    label_id: str | None = None
    label_name: str | None = None
    if by_normalized:
        label_id, label_name = next(iter(by_normalized.values()))

    def _differs(field: str) -> bool:
        values = {getattr(parsed, field) for parsed in actions}
        return len(values) > 1

    # Every action but never-spam must agree across members: a
    # difference blocks the domain instead of being unioned away.
    for attr, reason in (
        ("archive", "archive differs across members"),
        ("star", "star differs across members"),
        ("mark_read", "mark-read differs across members"),
        ("mark_important", "mark-important differs across members"),
        ("never_important", "never-important differs across members"),
        ("forward_to", "forwarding differs across members"),
    ):
        if _differs(attr):
            return _skipped_domain(domain, members, reason)
    first = actions[0]
    replacement = ConsolidateDomain(
        domain=domain,
        members=members,
        label_id=label_id,
        label_name=label_name,
        archive=first.archive,
        never_spam=any(parsed.never_spam for parsed in actions),
        star=first.star,
        mark_read=first.mark_read,
        mark_important=first.mark_important,
        never_important=first.never_important,
        forward_to=first.forward_to,
        gains_label_froms=tuple(
            member.from_address
            for member, parsed in zip(members, actions, strict=True)
            if label_name is not None and not parsed.label_ids
        ),
        gains_never_spam_froms=tuple(
            member.from_address
            for member, parsed in zip(members, actions, strict=True)
            if any(p.never_spam for p in actions) and not parsed.never_spam
        ),
    )
    if not replacement.replacement_body()["action"]:
        return _skipped_domain(domain, members, "replacement would have no action")
    return replacement


def consolidate_plan_summary(plan: ConsolidatePlan) -> list[str]:
    """The plan as printable lines (no API calls beyond the build)."""
    lines = [
        "Filter consolidation plan (from the live filter list):",
        f"  live list: {plan.seen_filters:,} filter(s) seen in "
        f"{plan.list_calls} list call(s), "
        f"stabilized: "
        f"{'yes' if plan.stabilized else 'no — some filters may be unseen'}",
    ]
    if not plan.domains and not plan.untouched:
        return lines + ["  no filters found."]
    if plan.consolidatable:
        lines.append(
            f"  {len(plan.consolidatable)} domain(s) to consolidate: "
            f"{plan.deletes:,} filter(s) -> {plan.creates} replacement(s) "
            f"(net {plan.net_filters:+,}, "
            f"{plan.seen_filters + plan.net_filters:,} total)"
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

    One row per domain (consolidate or skip), in domain order.
    Columns are ``domain``, ``replacement_from``, ``label``,
    ``archive``, ``never_spam``, ``members``, ``member_froms``,
    ``gains``, ``status``, ``reason``, ``deletes_planned``,
    ``creates_planned``. Untouched filters are not rows; they are
    named in the printed summary. The parent directory is created
    when needed. Returns the path written.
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
                "status",
                "reason",
                "deletes_planned",
                "creates_planned",
            ],
        )
        writer.writeheader()
        for domain in plan.domains:
            writer.writerow(
                {
                    "domain": domain.domain,
                    "replacement_from": domain.domain
                    if domain.status == "consolidate"
                    else "",
                    "label": domain.label_name or "",
                    "archive": str(domain.archive).lower()
                    if domain.status == "consolidate"
                    else "",
                    "never_spam": str(domain.never_spam).lower()
                    if domain.status == "consolidate"
                    else "",
                    "members": len(domain.members),
                    "member_froms": "; ".join(
                        sorted(m.from_address for m in domain.members)
                    ),
                    "gains": "; ".join(domain.gains)
                    if domain.status == "consolidate"
                    else "",
                    "status": domain.status,
                    "reason": domain.reason,
                    "deletes_planned": len(domain.members)
                    if domain.status == "consolidate"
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


def apply_consolidate_plan(
    service: GmailService,
    plan: ConsolidatePlan,
    settings: Any | None = None,
) -> ConsolidateResult:
    """Execute *plan* against the live account; return a summary.

    The live filters are re-listed and the plan recomputed, and a
    domain is acted on only if it is still present with the same
    membership and the same replacement action — a domain that
    gained or lost a filter since the plan is skipped whole, not
    consolidated partway. Then per domain, in order: delete that
    domain's old filters by live ID, create the replacement, and
    verify it exists live before moving to the next domain. A
    single delete Gmail refuses with HTTP 400 or 404 is skipped
    with a note and the run continues; a create that fails is
    reported and the run continues with the next domain (that
    domain's old filters stay deleted — its mail still arrives, in
    the inbox unlabeled, until a replacement is created). Anything
    else still aborts the run. Every domain logs its own progress
    line as it runs, so a long apply never sits silent.
    """
    result = ConsolidateResult()
    fresh = build_consolidate_plan(service, settings)
    fresh_by_domain = {domain.domain: domain for domain in fresh.domains}
    for domain in plan.consolidatable:
        fresh_domain = fresh_by_domain.get(domain.domain)
        if (
            fresh_domain is None
            or fresh_domain.status != "consolidate"
            or fresh_domain.signature() != domain.signature()
        ):
            note = (
                f"{domain.domain}: no longer matches the plan, "
                "skipped — re-run to re-plan it"
            )
            logger.warning("Skipped filter consolidation: %s", note)
            result.skipped.append(note)
            continue
        started = time.monotonic()
        typer.echo(
            f"Consolidating {domain.domain} ({len(domain.members)} filter(s))...",
            err=True,
        )
        for member in fresh_domain.members:
            if "@" not in member.from_address:
                # Defensive: a delete is matched by exact old
                # from-address + live ID, never by domain — a bare
                # domain member must never be deleted here.
                note = (
                    f"{member.from_address} ({member.filter_id}): not a "
                    "single-address filter, skipped"
                )
                logger.warning("Skipped filter consolidation: %s", note)
                result.skipped.append(note)
                continue
            try:
                delete_filter(service, member.filter_id, settings)
            except HttpError as exc:
                status = _skippable_status(exc)
                if status is None:
                    raise
                note = (
                    f"delete: HTTP {status}: {member.from_address} ({member.filter_id})"
                )
                logger.warning("Skipped filter consolidation: %s", note)
                result.skipped.append(note)
                continue
            result.deleted += 1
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
