"""Check one Gmail label's messages against the local archive, fetch what's missing.

Run from the project root, in the project venv::

    python scripts/archive_missing_label.py [--label NAME]
        [--exports-dir exports] [--limit N] [--yes] [--no-index-check]

The check runs in two stages so a huge label never surprises you.
First it resolves the label name to a Gmail label ID and lists the
label's messages (IDs only — cheap: 5 units a page) and prints the
live count. Then it fetches only the ``Message-ID`` header per
message (~5 units each, paced) and compares each one against the
local archive, and prints the review: live messages, unique messages
(by Message-ID), already archived, missing, and duplicates within
live (the same Message-ID listed twice — Gmail does this). Only
after you confirm does it archive exactly the missing messages,
with ``.eml`` saved, using the toolkit's own archive path (same
dedup, slicing, quota pacing, and retry as ``archive recent``).

The "already archived" check reads ``<exports-dir>/index.db`` (the
toolkit's SQLite index). Run ``gmail-toolkit index update`` first
to make it exact: a message archived since the last index update
is on disk but not in the index, so it shows as missing — the
archive step's own dedup is the backstop and skips it with the
proper reason instead of writing it twice. With
``--no-index-check`` the index is not consulted at all: every live
message counts as missing and the archive step's dedup is the only
protection against duplicates.

Design note: the index has no Gmail-ID column — the Gmail ID lives
only in report frontmatter and is not indexed — so the check keys
on the RFC Message-ID, which the index does store
(``messages.message_id``). That is why the review fetches headers
and why it keeps ``archive_missing.py``'s unique/duplicates
accounting: two live messages can share one Message-ID, and only
the first copy is archived. The index lookup itself is one scan
(``SELECT message_id FROM messages``), not one query per message:
without an index on that column, a per-message lookup would rescan
the table every time.

The quota limiter is installed exactly as the CLI installs it (same
budget, same burst) before any API call: a standalone script does
not get the CLI's limiter automatically, and without it the header
check would go out unpaced.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from gmail_toolkit.auth import get_gmail_service
from gmail_toolkit.cli.archive_sender import archive_message_ids
from gmail_toolkit.cli.main import _install_quota_limiter
from gmail_toolkit.gmail_api import (
    _normalize_label_name,
    batch_get_message_metadata,
    list_labels,
    list_message_ids,
)
from gmail_toolkit.index_db import default_db_path
from gmail_toolkit.process_email import headers_dict
from gmail_toolkit.services import GmailService

# Live counts above this get an extra confirmation before the header
# check, because the check costs ~5 units per message.
LARGE_COUNT_THRESHOLD = 500

# One archived message costs a full fetch plus a raw fetch: 5 + 5 units.
ARCHIVE_COST_PER_MESSAGE = 10


def confirm(prompt: str, *, assume_yes: bool = False) -> bool:
    """Ask *prompt* as a yes/no question (default no); --yes skips it."""
    if assume_yes:
        return True
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes"}


def resolve_label(service: GmailService, name: str) -> tuple[str, str]:
    """Resolve a label name to its (id, live name) via the normalized match.

    Gmail compares label names case-insensitively and equates
    separators, so the match is on the normalized key (casefolded,
    separators stripped) — the same lookup the labels commands use.
    Raises ValueError when the name matches no label or more than one.
    """
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("label must not be empty")
    wanted = _normalize_label_name(cleaned)
    matches = [
        (str(label.get("id", "")), str(label.get("name", "")))
        for label in list_labels(service)
        if _normalize_label_name(str(label.get("name", ""))) == wanted
    ]
    if not matches:
        raise ValueError(f"no label named {cleaned!r}")
    if len(matches) > 1:
        names = ", ".join(repr(label_name) for _label_id, label_name in matches)
        raise ValueError(f"multiple labels match {cleaned!r}: {names}")
    return matches[0]


@dataclass(frozen=True)
class LiveMessage:
    """One live message, reduced to what the archive check needs."""

    gmail_id: str
    message_id: str  # "" when the Message-ID header is absent


def extract_live_messages(
    gmail_ids: list[str], metadata_responses: list[dict]
) -> list[LiveMessage]:
    """Pull Message-ID out of metadata responses, in list order."""
    messages: list[LiveMessage] = []
    for gmail_id, response in zip(gmail_ids, metadata_responses, strict=True):
        headers = headers_dict(response.get("payload", {}) or {})
        messages.append(
            LiveMessage(
                gmail_id=gmail_id,
                message_id=headers.get("message-id", "").strip(),
            )
        )
    return messages


def load_archived_message_ids(db_path: Path) -> set[str]:
    """Return every Message-ID in the index at *db_path*.

    One scan, not one query per ID: there is no index on
    ``message_id``, so a per-message lookup would rescan the table
    every time. Raises FileNotFoundError when the database is absent
    and lets sqlite3.Error propagate when it cannot be read.
    """
    if not db_path.is_file():
        raise FileNotFoundError(f"No index found: {db_path}")
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT message_id FROM messages WHERE message_id IS NOT NULL"
        ).fetchall()
    finally:
        connection.close()
    return {str(row[0]) for row in rows}


@dataclass(frozen=True)
class Review:
    """Live-vs-local counts for one label, plus what to fetch."""

    live: int  # Gmail IDs listed
    unique: int  # distinct Message-IDs, header-less messages counted singly
    imported: int  # already in the local archive
    missing: int  # not in the local archive (first occurrence each)
    duplicates: int  # same Message-ID listed twice within live
    missing_gmail_ids: list[str]  # first Gmail ID per missing message


def classify_live(messages: list[LiveMessage], archived_ids: set[str]) -> Review:
    """Classify each live message against the indexed Message-IDs.

    A message with no Message-ID header cannot be proven archived
    from headers alone, so it counts as missing: the archive step's
    own dedup is the backstop and skips it with the proper reason if
    it is already present.
    """
    seen: set[str] = set()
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
        if message.message_id in seen:
            duplicates += 1
            continue
        seen.add(message.message_id)
        unique += 1
        if message.message_id in archived_ids:
            imported += 1
        else:
            missing += 1
            missing_gmail_ids.append(message.gmail_id)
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
            "Check one Gmail label's messages against the local archive "
            "and fetch what's missing."
        )
    )
    parser.add_argument(
        "--label",
        default=None,
        help="label name (e.g. Coupons); prompted for when omitted",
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
    parser.add_argument(
        "--no-index-check",
        action="store_true",
        help="skip the index lookup: every live message counts as "
        "missing and the archive step's dedup is the backstop",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive integer")
    return args


def main(argv: list[str] | None = None) -> int:
    """Run the check-and-fetch; return a process exit code."""
    args = parse_args(argv)
    label = args.label
    if label is None:
        try:
            label = input("Label: ").strip()
        except EOFError:
            label = ""
    _install_quota_limiter()
    service: GmailService = get_gmail_service()
    try:
        label_id, label_name = resolve_label(service, label or "")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"Label: {label_name} ({label_id})")
    gmail_ids = list_message_ids(service, label_ids=[label_id], max_results=args.limit)
    print(f"Live messages in label {label_name!r}: {len(gmail_ids)}")
    if not gmail_ids:
        print("No messages found.")
        return 0
    if args.no_index_check:
        print(
            "Index check skipped (--no-index-check): every live message "
            "counts as missing; the archive step's per-sender dedup is "
            "the backstop against duplicates."
        )
        print(f"Live messages (Gmail IDs): {len(gmail_ids)}")
        print("Already archived: (not checked)")
        print(f"Missing: {len(gmail_ids)}")
        missing_gmail_ids = list(gmail_ids)
    else:
        if len(gmail_ids) > LARGE_COUNT_THRESHOLD and not args.yes:
            print(
                f"Warning: {len(gmail_ids)} live messages — the Message-ID "
                "check costs ~5 units per message (paced), so this takes "
                "a while."
            )
            if not confirm(
                "Fetch Message-ID headers and compare against the local archive?"
            ):
                print("Aborted — nothing archived.")
                return 0
        # The index loads before any header fetch, so a missing index
        # fails fast instead of spending ~5 units per message first.
        db_path = default_db_path(args.exports_dir)
        try:
            archived_ids = load_archived_message_ids(db_path)
        except FileNotFoundError:
            print(
                f"Error: no index found at {db_path} "
                "(run `gmail-toolkit index update` first, or re-run "
                "with --no-index-check)",
                file=sys.stderr,
            )
            return 1
        except sqlite3.Error as exc:
            print(
                f"Error: index at {db_path} could not be read: {exc} "
                "(run `gmail-toolkit index update` first, or re-run "
                "with --no-index-check)",
                file=sys.stderr,
            )
            return 1
        print(
            f"Fetching Message-ID headers for {len(gmail_ids)} message(s)...",
        )
        metadata = batch_get_message_metadata(service, gmail_ids, ["Message-ID"])
        print(
            "Already-archived counts come from "
            f"{db_path}; run `gmail-toolkit index update` first to make "
            "them exact."
        )
        review = classify_live(extract_live_messages(gmail_ids, metadata), archived_ids)
        print(f"Live messages (Gmail IDs): {review.live}")
        print(f"Unique messages (by Message-ID): {review.unique}")
        print(f"Already archived: {review.imported}")
        print(f"Missing: {review.missing}")
        print(f"Duplicates within live: {review.duplicates}")
        if review.missing == 0:
            print("Nothing missing.")
            return 0
        missing_gmail_ids = review.missing_gmail_ids
    missing = len(missing_gmail_ids)
    print(
        f"Estimated archive cost: ~{missing * ARCHIVE_COST_PER_MESSAGE} "
        f"units ({missing} message(s) x "
        f"~{ARCHIVE_COST_PER_MESSAGE} units)."
    )
    if not args.yes and not confirm(f"Archive {missing} missing message(s)?"):
        print("Aborted — nothing archived.")
        return 0
    archived, skipped = archive_message_ids(
        service,
        missing_gmail_ids,
        exports_dir=args.exports_dir,
        save_eml=True,
        label=False,
    )
    print(f"{archived} archived, {skipped} skipped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
