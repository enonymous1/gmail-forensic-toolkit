"""Check a sender's live Gmail against the local archive, fetch what's missing.

Run from the project root, in the project venv::

    python scripts/archive_missing.py [--from DOMAIN-OR-ADDRESS]
        [--exports-dir exports] [--limit N] [--yes]

The check runs in two stages so a huge sender never surprises you.
First it lists the live matches (cheap: 5 units a page) and prints the
live count. Then it fetches only the ``Message-ID`` and ``From`` headers
per message (~5 units each, paced) and compares each one against the
local archive, and prints the review: live messages, unique messages
(by Message-ID), already archived, missing, and duplicates within live
(the same Message-ID listed twice — Gmail does this, see below).
Only after you confirm does it archive exactly the missing messages,
with ``.eml`` saved, using the toolkit's own archive path (same
dedup, slicing, quota pacing, and retry as ``archive recent``).

Why the review matters: Gmail's list can return the same Message-ID
more than once, so a ``--limit N`` archive run can spend its whole
limit on duplicates and never reach the older messages (seen live
2026-11-24: 37 listings for 20 unique 000webhost messages, and the
first ``--limit 20`` run only reached the newest 10). This script
counts the unique messages first, so nothing hides behind a duplicate.

The quota limiter is installed exactly as the CLI installs it (same
budget, same burst) before any API call: a standalone script does
not get the CLI's limiter automatically, and without it the header
check would go out unpaced.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from email.utils import parseaddr
from pathlib import Path

from gmail_toolkit.auth import get_gmail_service
from gmail_toolkit.branding import resolve_brand
from gmail_toolkit.cli.archive_sender import archive_message_ids
from gmail_toolkit.cli.main import _install_quota_limiter
from gmail_toolkit.cli.mbox import _DedupeTracker
from gmail_toolkit.gmail_api import (
    batch_get_message_metadata,
    list_message_ids,
)
from gmail_toolkit.paths import sender_directory_path
from gmail_toolkit.process_email import headers_dict
from gmail_toolkit.services import GmailService

# Live counts above this get an extra confirmation before the header
# check, because the check costs ~5 units per message.
LARGE_COUNT_THRESHOLD = 500

# One archived message costs a full fetch plus a raw fetch: 5 + 5 units.
ARCHIVE_COST_PER_MESSAGE = 10


def build_query(sender: str) -> str:
    """Return the Gmail search query for a domain or a full address."""
    cleaned = sender.strip()
    if not cleaned:
        raise ValueError("sender must not be empty")
    return f"from:{cleaned}"


def confirm(prompt: str, *, assume_yes: bool = False) -> bool:
    """Ask *prompt* as a yes/no question (default no); --yes skips it."""
    if assume_yes:
        return True
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes"}


@dataclass(frozen=True)
class LiveMessage:
    """One live message, reduced to what the archive check needs."""

    gmail_id: str
    message_id: str  # "" when the Message-ID header is absent
    sender: str  # bare address from the From header


def extract_live_messages(
    gmail_ids: list[str], metadata_responses: list[dict]
) -> list[LiveMessage]:
    """Pull Message-ID + From out of metadata responses, in list order.

    Mirrors the archive path's sender handling: the bare address from
    the From header, falling back to the whole header when there is no
    address to parse (the archive path uses "Unknown Sender" the same
    way), so the review classifies each message against the same
    sender directory the archive step would file it under.
    """
    messages: list[LiveMessage] = []
    for gmail_id, response in zip(gmail_ids, metadata_responses, strict=True):
        headers = headers_dict(response.get("payload", {}) or {})
        message_id = headers.get("message-id", "").strip()
        sender_raw = headers.get("from", "Unknown Sender")
        _name, address = parseaddr(sender_raw)
        messages.append(
            LiveMessage(
                gmail_id=gmail_id,
                message_id=message_id,
                sender=address or sender_raw,
            )
        )
    return messages


@dataclass(frozen=True)
class Review:
    """Live-vs-local counts for one sender, plus what to fetch."""

    live: int  # Gmail IDs listed
    unique: int  # distinct Message-IDs, header-less messages counted singly
    imported: int  # already in the local archive
    missing: int  # not in the local archive (first occurrence each)
    duplicates: int  # same Message-ID listed twice within live
    missing_gmail_ids: list[str]  # first Gmail ID per missing message


def classify_live(
    messages: list[LiveMessage],
    exports_dir: Path,
    brands_path: Path | None = None,
) -> Review:
    """Classify each live message against the local archive.

    A message with no Message-ID header cannot be proven archived
    from headers alone, so it counts as missing: the archive step's
    own dedup is the backstop and skips it with the proper reason if
    it is already present.
    """
    tracker = _DedupeTracker(exports_dir)
    imported = 0
    missing = 0
    duplicates = 0
    unique = 0
    missing_gmail_ids: list[str] = []
    for message in messages:
        if not message.message_id:
            missing += 1
            unique += 1
            missing_gmail_ids.append(message.gmail_id)
            continue
        brand = resolve_brand(message.sender, brands_path)
        sender_dir = sender_directory_path(exports_dir, brand, message.sender)
        status = tracker.status(message.message_id, sender_dir)
        if status == "imported":
            imported += 1
            unique += 1
        elif status == "missing":
            missing += 1
            unique += 1
            missing_gmail_ids.append(message.gmail_id)
        else:  # "seen": this Message-ID already appeared in this run
            duplicates += 1
    return Review(
        live=len(messages),
        unique=unique,
        imported=imported,
        missing=missing,
        duplicates=duplicates,
        missing_gmail_ids=missing_gmail_ids,
    )


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the script's command line."""
    parser = argparse.ArgumentParser(
        description=(
            "Check a sender's live Gmail against the local archive "
            "and fetch what's missing."
        )
    )
    parser.add_argument(
        "--from",
        dest="sender",
        default=None,
        help="sender domain (000webhost.com) or full address "
        "(clients@000webhost.com); prompted for when omitted",
    )
    parser.add_argument(
        "--exports-dir",
        type=Path,
        default=Path("exports"),
        help="root directory of the local archive (default: exports)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum live messages to consider",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="skip both confirmations",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive integer")
    return args


def main(argv: list[str] | None = None) -> int:
    """Run the check-and-fetch; return a process exit code."""
    args = parse_args(argv)
    sender = args.sender
    if sender is None:
        try:
            sender = input("From (domain or address): ").strip()
        except EOFError:
            sender = ""
    try:
        query = build_query(sender)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    _install_quota_limiter()
    service: GmailService = get_gmail_service()
    gmail_ids = list_message_ids(service, query, max_results=args.limit)
    print(f"Live messages matching {query}: {len(gmail_ids)}")
    if not gmail_ids:
        print("No messages found.")
        return 0
    if len(gmail_ids) > LARGE_COUNT_THRESHOLD and not args.yes:
        print(
            f"Warning: {len(gmail_ids)} live messages — the header check "
            "costs ~5 units per message (paced), so this takes a while."
        )
        if not confirm("Fetch headers and compare against the local archive?"):
            print("Aborted — nothing archived.")
            return 0
    print(
        f"Fetching Message-ID headers for {len(gmail_ids)} message(s)...",
    )
    metadata = batch_get_message_metadata(service, gmail_ids, ["Message-ID", "From"])
    review = classify_live(extract_live_messages(gmail_ids, metadata), args.exports_dir)
    print(f"Live messages (Gmail IDs): {review.live}")
    print(f"Unique messages (by Message-ID): {review.unique}")
    print(f"Already archived: {review.imported}")
    print(f"Missing: {review.missing}")
    print(f"Duplicates within live: {review.duplicates}")
    if review.missing == 0:
        print("Nothing missing.")
        return 0
    print(
        f"Estimated archive cost: ~{review.missing * ARCHIVE_COST_PER_MESSAGE} "
        f"units ({review.missing} message(s) x "
        f"~{ARCHIVE_COST_PER_MESSAGE} units)."
    )
    if not args.yes and not confirm(f"Archive {review.missing} missing message(s)?"):
        print("Aborted — nothing archived.")
        return 0
    archived, skipped = archive_message_ids(
        service,
        review.missing_gmail_ids,
        exports_dir=args.exports_dir,
        save_eml=True,
        label=False,
    )
    print(f"{archived} archived, {skipped} skipped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
