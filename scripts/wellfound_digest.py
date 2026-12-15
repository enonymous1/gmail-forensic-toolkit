"""Find, check, archive, and extract Wellfound job-digest emails.

Run from the project root, in the project venv::

    python scripts/wellfound_digest.py [--from ADDRESS] [--days N | --since YYYY-MM-DD]
        [--exports-dir exports] [--limit N] [--archive] [--extract]
        [--output JSON] [--csv] [--label] [--yes] [--dry-run]

The digests are the daily "Get job alerts for this search" emails
Wellfound sends from ``team@hi.wellfound.com``. The script runs in
stages, each flag adding one:

1. **Find / check (default, no flags).** Lists the live matches
   (cheap: 5 units a page), prints a date/subject table, then fetches
   only the ``Message-ID``, ``From``, ``Subject`` and ``Date`` headers
   (~5 units each, paced) and classifies each message against the
   local archive: live, unique (by Message-ID), already archived,
   missing, duplicates within live. Same two-stage review and dedup
   as ``scripts/archive_missing.py`` — Gmail's list can return the
   same Message-ID more than once, so the review counts unique
   messages first and nothing hides behind a duplicate.
2. **Archive (``--archive``).** Archives exactly the missing
   messages with ``save_eml=True`` — the ``.eml`` beside each report
   is what the extract stage reads — using the toolkit's own archive
   path (same dedup, slicing, quota pacing, and retry as
   ``archive recent``). Asks first unless ``--yes``; ``--dry-run``
   prints what would be archived and stops. ``--label`` also files
   each message live under its derived brand label.
3. **Extract (``--extract``).** Local only, no Gmail API calls: reads
   the archived ``.eml`` files for the sender, harvests the
   Wellfound job links, sanitizes them, and writes one JSON record
   per job link (plus a CSV copy with ``--csv``) to
   ``<sender-dir>/wellfound-digest-jobs.json`` (or ``--output``).
   A message with no job link is counted as unparsed and its subject
   printed — never silently dropped.

**Scheduling.** The non-interactive form is
``--days 2 --yes --archive --extract``: it archives anything new
since two days ago and refreshes the job export, prints a one-line
summary for the cron log, and exits 0 when nothing is new. See
``scripts/README.md`` for the cron and Task Scheduler examples.

**Digest format — unverified.** No digest email has arrived yet
(alerts were only turned on 2026-11-24), so the job-card layout is
unknown and the extractor does not guess at it. Version 1 harvests
only what is format-agnostic: the canonical
``wellfound.com/jobs/<id>-<slug>`` links in the message, with the
link text as the job title when it is one (generic "View job" /
"Apply" labels are not titles). Company, salary, and location are
left null until a real digest shows where they sit relative to each
link — the raw ``.eml`` is preserved in the archive for exactly
that refinement. The export's ``meta`` block records
``"format": "unverified"`` until then.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup

from gmail_toolkit.auth import get_gmail_service
from gmail_toolkit.branding import resolve_brand
from gmail_toolkit.cli.archive_sender import archive_message_ids
from gmail_toolkit.cli.main import _install_quota_limiter
from gmail_toolkit.cli.mbox import _DedupeTracker
from gmail_toolkit.deals_extract import UnreadableEmlError
from gmail_toolkit.gmail_api import (
    batch_get_message_metadata,
    list_message_ids,
)
from gmail_toolkit.paths import sender_directory_path, write_text_atomic
from gmail_toolkit.process_email import headers_dict
from gmail_toolkit.services import GmailService

DEFAULT_SENDER = "team@hi.wellfound.com"

# One archived message costs a full fetch plus a raw fetch: 5 + 5 units.
ARCHIVE_COST_PER_MESSAGE = 10

# Live counts above this get an extra confirmation before the header
# check, because the check costs ~5 units per message.
LARGE_COUNT_THRESHOLD = 500

# Query params that carry nothing but tracking; stripped from job URLs.
_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "mc_cid",
    "mc_eid",
    "_hsenc",
    "_hsmi",
    "fbclid",
    "gclid",
    "vero_id",
    "vero_conv",
}

# Query params that sometimes wrap the real URL in a click redirect
# (``?url=https://wellfound.com/jobs/...``). Only unwrapped when the
# value is itself a Wellfound job URL — never to another host.
_REDIRECT_PARAMS = ("url", "u", "redirect", "target", "dest", "destination")

# Link labels that are not job titles.
_GENERIC_LABELS = {
    "view job",
    "view jobs",
    "apply",
    "apply now",
    "learn more",
    "see job",
    "see more",
    "view",
}

# A canonical job URL: /jobs/<digits> or /jobs/<digits>-<slug>.
_JOB_PATH_RE = re.compile("^/jobs/[0-9]+(?:-[^/?#]*)?$")
_JOB_ID_RE = re.compile("^/jobs/([0-9]+)")

# Bare job URLs in a plain-text part (anchors cover the HTML part).
_BARE_JOB_URL_RE = re.compile(
    "https?://(?:www[.])?wellfound[.]com/jobs/[0-9]+(?:-[A-Za-z0-9_./~%+-]*)?"
)


def build_query(sender: str, since: date | None = None) -> str:
    """Return the Gmail search query for *sender*, plus an after-date."""
    cleaned = sender.strip()
    if not cleaned:
        raise ValueError("sender must not be empty")
    query = f"from:{cleaned}"
    if since is not None:
        query += f" after:{since.year:04d}/{since.month:02d}/{since.day:02d}"
    return query


def resolve_since(days: int | None, since: str | None) -> date | None:
    """Resolve ``--days N`` / ``--since YYYY-MM-DD`` to one date."""
    if days is not None and since is not None:
        raise ValueError("use only one of --days and --since")
    if days is not None:
        if days <= 0:
            raise ValueError("--days must be a positive integer")
        return date.today() - timedelta(days=days)
    if since is not None:
        try:
            return datetime.strptime(since, "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("--since must be YYYY-MM-DD") from None
    return None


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
    """One live message, reduced to what the check needs."""

    gmail_id: str
    message_id: str  # "" when the Message-ID header is absent
    sender: str  # bare address from the From header
    subject: str
    date: str  # Date header as written ("" when absent)


def extract_live_messages(
    gmail_ids: list[str], metadata_responses: list[dict]
) -> list[LiveMessage]:
    """Pull Message-ID + From + Subject + Date out of metadata responses."""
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
                subject=headers.get("subject", "").strip(),
                date=headers.get("date", "").strip(),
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


def _is_wellfound_job_url(url: str) -> bool:
    """True when *url* is a wellfound.com job URL."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if parsed.netloc.lower() not in {"wellfound.com", "www.wellfound.com"}:
        return False
    return _JOB_PATH_RE.match(parsed.path or "") is not None


def sanitize_job_url(raw: str) -> str | None:
    """Return the canonical job URL for *raw*, or None when it is not one.

    Unwraps a click-redirect parameter when its value is itself a
    Wellfound job URL, strips tracking query params and the fragment,
    and normalizes the host to ``wellfound.com``. Anything that is not
    a Wellfound job URL — a tracking pixel, an unsubscribe link, a
    link to another host — returns None and is never exported.
    """
    url = html.unescape(raw.strip()).strip(".,;:!?)'\"")
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    for name in _REDIRECT_PARAMS:
        values = parse_qs(parsed.query).get(name)
        if values:
            inner = html.unescape(values[0]).strip()
            if _is_wellfound_job_url(inner):
                return sanitize_job_url(inner)
    if not _is_wellfound_job_url(url):
        return None
    kept = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS
    ]
    clean = parsed._replace(
        scheme="https",
        netloc="wellfound.com",
        query=urlencode(kept),
        fragment="",
    )
    return urlunparse(clean)


def _job_id(url: str) -> str:
    """Return the numeric job id from a canonical job URL."""
    match = _JOB_ID_RE.match(urlparse(url).path or "")
    return match.group(1) if match else ""


def harvest_job_links(
    html_text: str | None, plain_text: str | None
) -> list[dict[str, str | None]]:
    """Harvest canonical Wellfound job links from a message's parts.

    HTML anchors give the link text as the job title (generic labels
    excluded); bare URLs in the plain-text part give the link with no
    title. Duplicates collapse on the URL, first title wins.
    """
    found: dict[str, str | None] = {}
    if html_text:
        soup = BeautifulSoup(html_text, "html.parser")
        for anchor in soup.find_all("a", href=True):
            url = sanitize_job_url(str(anchor["href"]))
            if url is None or url in found:
                continue
            label = anchor.get_text(" ", strip=True)
            title = label if label and label.lower() not in _GENERIC_LABELS else None
            found[url] = title
    if plain_text:
        for match in _BARE_JOB_URL_RE.finditer(plain_text):
            url = sanitize_job_url(match.group(0))
            if url is not None and url not in found:
                found[url] = None
    return [
        {"url": url, "job_id": _job_id(url), "title": title}
        for url, title in found.items()
    ]


@dataclass
class DigestMessage:
    """One archived digest .eml, reduced to what the extract needs."""

    message_id: str
    subject: str
    date: str  # YYYY-MM-DD when the Date header parses, else as written
    jobs: list[dict[str, str | None]] = field(default_factory=list)


def _message_parts(eml_path: Path) -> tuple[str | None, str | None]:
    """Return the (plain-text, HTML) bodies of a saved .eml file."""
    try:
        with eml_path.open("rb") as handle:
            message = BytesParser(policy=policy.default).parse(handle)
    except Exception as exc:
        raise UnreadableEmlError(f"cannot parse {eml_path}: {exc}") from exc
    plain: str | None = None
    html_part: str | None = None
    if message.is_multipart():
        for part in message.walk():
            content_type = part.get_content_type()
            try:
                text = part.get_content()
            except Exception:
                continue
            if not isinstance(text, str):
                continue
            if content_type == "text/plain" and plain is None:
                plain = text
            elif content_type == "text/html" and html_part is None:
                html_part = text
    else:
        try:
            text = message.get_content()
        except Exception:
            text = None
        if isinstance(text, str):
            if message.get_content_type() == "text/html":
                html_part = text
            else:
                plain = text
    return plain, html_part


def extract_jobs_from_eml(eml_path: Path) -> DigestMessage:
    """Harvest the job links from one archived digest .eml."""
    plain, html_part = _message_parts(eml_path)
    if plain is None and html_part is None:
        raise UnreadableEmlError(f"no text or HTML part in {eml_path}")
    with eml_path.open("rb") as handle:
        message = BytesParser(policy=policy.default).parse(handle)
    message_id = str(message.get("Message-ID", "") or "").strip()
    subject = str(message.get("Subject", "") or "").strip()
    date_raw = str(message.get("Date", "") or "").strip()
    try:
        parsed_date = parsedate_to_datetime(date_raw) if date_raw else None
    except (TypeError, ValueError):
        parsed_date = None
    date_text = parsed_date.date().isoformat() if parsed_date else date_raw
    return DigestMessage(
        message_id=message_id,
        subject=subject,
        date=date_text,
        jobs=harvest_job_links(html_part, plain),
    )


JOB_FIELDS: list[str] = [
    "job_id",
    "title",
    "company",
    "location",
    "salary",
    "url",
    "source_message_id",
    "source_date",
    "source_subject",
]


def extract_digest_jobs(
    sender_dir: Path,
) -> tuple[list[dict[str, str | None]], list[DigestMessage], list[Path]]:
    """Extract jobs from every archived digest .eml in *sender_dir*.

    Returns ``(jobs, unparsed, unreadable)``: one record per unique
    job link (first source message wins), the messages with no job
    link, and the .eml files that could not be read at all.
    """
    jobs: dict[str, dict[str, str | None]] = {}
    unparsed: list[DigestMessage] = []
    unreadable: list[Path] = []
    for eml_path in sorted(sender_dir.glob("*.eml")):
        try:
            digest = extract_jobs_from_eml(eml_path)
        except UnreadableEmlError:
            unreadable.append(eml_path)
            continue
        if not digest.jobs:
            unparsed.append(digest)
            continue
        for job in digest.jobs:
            url = str(job["url"])
            if url in jobs:
                continue
            jobs[url] = {
                "job_id": job["job_id"],
                "title": job["title"],
                "company": None,
                "location": None,
                "salary": None,
                "url": url,
                "source_message_id": digest.message_id,
                "source_date": digest.date,
                "source_subject": digest.subject,
            }
    return list(jobs.values()), unparsed, unreadable


def write_jobs_json(
    jobs: list[dict[str, str | None]],
    unparsed: list[DigestMessage],
    unreadable: list[Path],
    sender: str,
    messages_scanned: int,
    path: Path,
) -> Path:
    """Write the job export JSON (atomic write, like the toolkit)."""
    payload = {
        "meta": {
            "sender": sender,
            "extracted_at": datetime.now().isoformat(timespec="seconds"),
            "format": "unverified",
            "format_note": (
                "No digest email had arrived when this extractor was "
                "written, so company, salary, and location are null "
                "until a real digest shows where they sit relative "
                "to each job link. Job URLs and link titles are read "
                "as written; nothing is guessed."
            ),
            "messages_scanned": messages_scanned,
            "messages_with_jobs": messages_scanned - len(unparsed) - len(unreadable),
            "messages_unparsed": len(unparsed),
            "messages_unreadable": len(unreadable),
            "jobs_found": len(jobs),
        },
        "jobs": jobs,
        "unparsed": [
            {
                "message_id": message.message_id,
                "subject": message.subject,
                "date": message.date,
            }
            for message in unparsed
        ],
        "unreadable": [str(path) for path in unreadable],
    }
    write_text_atomic(path, json.dumps(payload, indent=2) + "\n")
    return path


def write_jobs_csv(jobs: list[dict[str, str | None]], path: Path) -> Path:
    """Write the same jobs as CSV (empty fields stay empty)."""
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=JOB_FIELDS)
        writer.writeheader()
        for job in jobs:
            writer.writerow({key: job.get(key) or "" for key in JOB_FIELDS})
    return path


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the script's command line."""
    parser = argparse.ArgumentParser(
        description=(
            "Find, check, archive, and extract Wellfound job-digest "
            "emails from team@hi.wellfound.com."
        )
    )
    parser.add_argument(
        "--from",
        dest="sender",
        default=DEFAULT_SENDER,
        help=f"digest sender address (default: {DEFAULT_SENDER})",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="only consider messages from the last N days",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="only consider messages on/after YYYY-MM-DD",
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
        "--archive",
        action="store_true",
        help="archive the missing messages (asks first unless --yes)",
    )
    parser.add_argument(
        "--extract",
        action="store_true",
        help="extract job links from the archived .eml files to JSON "
        "(local only, no Gmail API calls)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="JSON export path (default: <sender-dir>/wellfound-digest-jobs.json)",
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        help="also write a CSV copy next to the JSON export",
    )
    parser.add_argument(
        "--label",
        action="store_true",
        help="file archived messages live under the derived brand label",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="skip confirmations (for scheduled runs)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would be archived/written, change nothing",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive integer")
    try:
        args.since_date = resolve_since(args.days, args.since)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def _print_review_table(messages: list[LiveMessage]) -> None:
    """Print the live matches as a date/subject table."""
    for message in messages:
        date_text = message.date
        try:
            parsed = parsedate_to_datetime(date_text) if date_text else None
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            date_text = parsed.date().isoformat()
        print(f"{date_text or '':10}  {message.subject}")


def main(argv: list[str] | None = None) -> int:
    """Run the find/check/archive/extract stages; return an exit code."""
    args = parse_args(argv)
    sender = args.sender.strip()
    if not sender:
        print("Error: sender must not be empty", file=sys.stderr)
        return 2
    brand = resolve_brand(sender)
    sender_dir = sender_directory_path(args.exports_dir, brand, sender)
    output = args.output or sender_dir / "wellfound-digest-jobs.json"

    archived = 0
    skipped = 0
    extracted = False
    if args.archive or not args.extract:
        # Live stage: list, then the header check and review.
        try:
            query = build_query(sender, args.since_date)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        _install_quota_limiter()
        service: GmailService = get_gmail_service()
        gmail_ids = list_message_ids(service, query, max_results=args.limit)
        print(f"Live messages matching {query}: {len(gmail_ids)}")
        if not gmail_ids:
            print("No messages found.")
        else:
            if len(gmail_ids) > LARGE_COUNT_THRESHOLD and not args.yes:
                print(
                    f"Warning: {len(gmail_ids)} live messages — the header "
                    "check costs ~5 units per message (paced), so this "
                    "takes a while."
                )
                if not confirm("Fetch headers and compare against the local archive?"):
                    print("Aborted — nothing archived.")
                    return 0
            print(
                f"Fetching headers for {len(gmail_ids)} message(s)...",
            )
            metadata = batch_get_message_metadata(
                service, gmail_ids, ["Message-ID", "From", "Subject", "Date"]
            )
            live = extract_live_messages(gmail_ids, metadata)
            _print_review_table(live)
            review = classify_live(live, args.exports_dir)
            print(f"Live messages (Gmail IDs): {review.live}")
            print(f"Unique messages (by Message-ID): {review.unique}")
            print(f"Already archived: {review.imported}")
            print(f"Missing: {review.missing}")
            print(f"Duplicates within live: {review.duplicates}")
            if args.archive and review.missing > 0:
                cost = review.missing * ARCHIVE_COST_PER_MESSAGE
                print(
                    f"Estimated archive cost: ~{cost} units "
                    f"({review.missing} message(s) x "
                    f"~{ARCHIVE_COST_PER_MESSAGE} units)."
                )
                if args.dry_run:
                    print(
                        f"Dry run — would archive {review.missing} missing message(s)."
                    )
                elif args.yes or confirm(
                    f"Archive {review.missing} missing message(s)?"
                ):
                    archived, skipped = archive_message_ids(
                        service,
                        review.missing_gmail_ids,
                        exports_dir=args.exports_dir,
                        save_eml=True,
                        label=args.label,
                    )
                    print(f"Archived: {archived}, skipped: {skipped}")
                else:
                    print("Aborted — nothing archived.")
            elif args.archive:
                print("Nothing missing.")

    if args.extract:
        eml_files = sorted(sender_dir.glob("*.eml"))
        if not eml_files:
            print(
                f"No archived .eml files found in {sender_dir} — "
                "run with --archive first."
            )
        elif args.dry_run:
            print(
                f"Dry run — would extract jobs from {len(eml_files)} "
                f".eml file(s) to {output}."
            )
        else:
            jobs, unparsed, unreadable = extract_digest_jobs(sender_dir)
            write_jobs_json(jobs, unparsed, unreadable, sender, len(eml_files), output)
            extracted = True
            print(
                f"Wrote {len(jobs)} job(s) from {len(eml_files)} message(s) to {output}"
            )
            if args.csv:
                csv_path = output.with_suffix(".csv")
                write_jobs_csv(jobs, csv_path)
                print(f"Wrote CSV copy to {csv_path}")
            for message in unparsed:
                print(f"Unparsed (no job links): {message.date} {message.subject}")
            for path in unreadable:
                print(f"Unreadable .eml: {path}")
            print(
                f"Summary: {len(eml_files)} message(s) scanned, "
                f"{len(jobs)} unique job(s), {len(unparsed)} unparsed, "
                f"{len(unreadable)} unreadable."
            )
            if not jobs and not unparsed and not unreadable:
                print("No digest messages extracted.")
    if not args.archive and not args.extract:
        print(
            "Check only — add --archive to fetch the missing messages, "
            "--extract to export jobs from the archive."
        )
    else:
        print(
            f"Done: archived {archived} (skipped {skipped})"
            + (f", extracted to {output}" if extracted else "")
            + "."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
