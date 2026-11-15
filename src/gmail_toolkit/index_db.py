"""SQLite search index derived from ``exports/``.

This is a cache, never a second store. ``exports/`` remains the only
source of truth: every row here is parsed from a report file, a labels
JSON, or a calendar CSV, and deleting the database is always a valid
recovery because rebuilding it just re-reads those files.

Staleness is handled by a manifest, not by trusting the caller: each
message row records its report's mtime and size, and ``update_index``
re-scans the directory listing (cheap, no parsing) and re-parses only
files that are new, changed, or gone. Nothing in the toolkit writes to
this database at archive/import time — there is exactly one writer
(the index commands) and one reader direction (files -> database) —
so the two can never disagree the way two writers can.

Schema (version 6):
- ``messages``: one row per ``*.md`` report, keyed by report path.
  Frontmatter fields plus tracking counts from the report's INFO
  block, plus the manifest columns (``mtime``, ``size``). Version 2
  added the metadata frontmatter gained at the same time: recipients,
  per-message labels, attachment count and names, the import source
  file, and threading and authentication headers. Version 3 adds
  ``attachment_paths``: where extracted attachments live, relative
  to their report. Version 4 adds ``eml_path``, ``eml_sha256``, and
  ``eml_bytes``: where the saved raw ``.eml`` lives, its hash from
  frontmatter, and its size from disk. Version 5 adds ``urls``,
  ``domains``, ``ips``, and ``attachment_sha256``: the structured
  indicators the import extracts (JSON lists from frontmatter).
  Version 6 adds ``date_utc``: the Unix epoch of the frontmatter
  wall-clock date in its timezone, for correct cross-timezone
  ordering (NULL when the date is unknown or the zone is). A
  database from an older schema is detected as a
  mismatch and fully rebuilt on update.
- ``messages_fts``: FTS5 over brand, sender, subject, and body as an
  EXTERNAL-content table over ``messages`` (``content='messages'``),
  so it holds only the index — the text lives in ``messages.body``.
  Version 7 moved the body there and stopped writing the search
  index one row at a time: a build writes ``messages`` only and
  rebuilds the index once at the end (``_rebuild_fts``), which is
  several times faster than per-row FTS inserts. The index is
  linked to ``messages`` by rowid, so searches join on
  ``m.rowid = messages_fts.rowid``. The new structured columns are
  not FTS terms; they are for exact filtering, not content search.
- ``participants``: one row per (message, bare address, role) —
  from/to/cc parsed from the report's formatted sender and
  recipient strings. Bcc is not in the report at all, so it is not
  here either. Rebuilt with the message row; the table exists so
  "every message involving X, in any role" is one indexed lookup
  instead of three LIKEs.
- ``labels``: the label inventory (``labels.json``), not per-message
  membership — that now lives on each ``messages`` row instead.
- ``events``: every exported calendar ``events.csv`` row.

Report discovery skips ``*.attachments`` directories (see
``paths.iter_report_paths``): extracted attachments live beside
their report, and a ``.md`` attachment must never be indexed or
listed as a report.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from email.utils import getaddresses
from pathlib import Path
from typing import Any

import yaml

from .branding import load_brands, resolve_brand_from_map
from .dates import wallclock_to_epoch
from .paths import (
    default_derived_dir,
    first_existing,
    iter_report_paths,
    write_text_atomic,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "7"

# Progress is reported every this many parsed reports, matching the
# mbox import's cadence. The callback gets (done, total).
_PROGRESS_EVERY = 1000

# The index is committed every this many written reports, not just
# once at the end, so a killed build leaves a valid partial database
# that `index update` can complete (it treats missing reports as added).
_COMMIT_EVERY = 1000

# Reports are parsed in batches of this many when workers are used.
_PARSE_BATCH = 200

_TRACKING_RE = re.compile(r"Pixels:\s*(\d+),\s*Links:\s*(\d+)")


def default_db_path(exports_dir: Path | str) -> Path:
    """Default index location: ``<exports-dir>/index.db``.

    ``exports/`` is git-ignored, so the database never lands in a
    commit, and it sits next to the files it indexes.
    """
    return Path(exports_dir) / "index.db"


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    return connection


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            report_path TEXT PRIMARY KEY,
            message_id TEXT,
            brand TEXT NOT NULL DEFAULT '',
            sender TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            date TEXT NOT NULL DEFAULT 'Unknown',
            date_utc INTEGER,
            type TEXT NOT NULL DEFAULT '',
            scope TEXT NOT NULL DEFAULT '',
            timezone TEXT NOT NULL DEFAULT '',
            tracking_pixels INTEGER NOT NULL DEFAULT 0,
            tracking_links INTEGER NOT NULL DEFAULT 0,
            recipients_to TEXT NOT NULL DEFAULT '',
            recipients_cc TEXT NOT NULL DEFAULT '',
            labels TEXT NOT NULL DEFAULT '[]',
            attachment_count INTEGER NOT NULL DEFAULT 0,
            attachment_names TEXT NOT NULL DEFAULT '[]',
            attachment_paths TEXT NOT NULL DEFAULT '[]',
            eml_path TEXT NOT NULL DEFAULT '',
            eml_sha256 TEXT NOT NULL DEFAULT '',
            eml_bytes INTEGER NOT NULL DEFAULT 0,
            source_file TEXT NOT NULL DEFAULT '',
            in_reply_to TEXT NOT NULL DEFAULT '',
            references_header TEXT NOT NULL DEFAULT '',
            reply_to TEXT NOT NULL DEFAULT '',
            auth_results TEXT NOT NULL DEFAULT '',
            urls TEXT NOT NULL DEFAULT '[]',
            domains TEXT NOT NULL DEFAULT '[]',
            ips TEXT NOT NULL DEFAULT '[]',
            attachment_sha256 TEXT NOT NULL DEFAULT '[]',
            mtime REAL NOT NULL,
            size INTEGER NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            brand, sender, subject, body,
            content='messages', content_rowid='rowid'
        );
        CREATE TABLE IF NOT EXISTS participants (
            report_path TEXT NOT NULL,
            address TEXT NOT NULL,
            role TEXT NOT NULL,
            PRIMARY KEY (report_path, address, role)
        );
        CREATE INDEX IF NOT EXISTS idx_participants_address
            ON participants (address);
        CREATE INDEX IF NOT EXISTS idx_participants_report
            ON participants (report_path);
        -- Narrow indexes so the home page counts, the per-day
        -- aggregation, and the sender/brand/date filters read the
        -- index instead of scanning the whole messages table (whose
        -- body column makes a full scan expensive at 300k rows).
        CREATE INDEX IF NOT EXISTS idx_messages_sender
            ON messages (sender);
        CREATE INDEX IF NOT EXISTS idx_messages_brand
            ON messages (brand);
        CREATE INDEX IF NOT EXISTS idx_messages_date_utc
            ON messages (date_utc);
        CREATE TABLE IF NOT EXISTS labels (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            type TEXT NOT NULL DEFAULT '',
            messages_total INTEGER,
            messages_unread INTEGER
        );
        CREATE TABLE IF NOT EXISTS events (
            calendar TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            start TEXT NOT NULL DEFAULT '',
            end TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            creator TEXT NOT NULL DEFAULT '',
            organizer TEXT NOT NULL DEFAULT '',
            attendees TEXT NOT NULL DEFAULT ''
        );
        """
    )
    connection.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (SCHEMA_VERSION,),
    )


def _schema_ok(connection: sqlite3.Connection) -> bool:
    try:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None and row["value"] == SCHEMA_VERSION


def _yaml_load(text: str) -> Any:
    """Parse YAML frontmatter, with the C loader when libyaml is present.

    ``yaml.CSafeLoader`` is the same safe schema as ``safe_load`` —
    no arbitrary objects — just the C implementation, roughly 4×
    faster on frontmatter (measured: 7.7s → 1.8s per 5,000 parses).
    PyYAML's wheels (including Windows) ship libyaml, so this is the
    normal path; a source install without libyaml falls back to the
    pure-Python loader and stays correct, just slower.
    """
    loader = getattr(yaml, "CSafeLoader", None)
    if loader is not None:
        return yaml.load(text, Loader=loader)
    return yaml.safe_load(text)


def _split_report(text: str) -> tuple[dict[str, Any], str, tuple[int, int]]:
    """Split a generated report into frontmatter, body, tracking counts.

    Mirrors the layout ``generate_forensic_markdown`` writes: a YAML
    block, an ``[!INFO]`` blockquote, a ``---`` separator, then the
    body. Anything that does not match degrades gracefully: no
    frontmatter means an empty dict and the whole text as body, no
    INFO block means zero tracking counts. Never raises on odd input.
    """
    if not text.startswith("---\n"):
        return {}, text, (0, 0)
    closing = text.find("\n---\n", 4)
    if closing == -1:
        return {}, text, (0, 0)
    try:
        data = _yaml_load(text[4:closing]) or {}
    except yaml.YAMLError:
        return {}, text, (0, 0)
    if not isinstance(data, dict):
        return {}, text, (0, 0)
    rest = text[closing + 5 :]
    # The generator puts a blank line after the closing ---, so rest
    # starts with "\n" before the [!INFO] blockquote, not with ">".
    # Strip it first or the blockquote strip below never fires — and the
    # INFO block's "Direct (1:1)" would pollute the FTS body with a "1"
    # term matching every report.
    rest = rest.lstrip("\n")
    info_lines: list[str] = []
    while rest.startswith(">"):
        line, _, rest = rest.partition("\n")
        info_lines.append(line)
    tracking_match = _TRACKING_RE.search("\n".join(info_lines))
    tracking = (
        (int(tracking_match.group(1)), int(tracking_match.group(2)))
        if tracking_match
        else (0, 0)
    )
    if rest.startswith("---\n"):
        rest = rest[4:].lstrip("\n")
    return data, rest, tracking


def _parse_report_file(path: Path, root: Path) -> tuple[dict[str, Any], str]:
    """Parse one report file into a messages row plus its FTS body."""
    text = path.read_text(encoding="utf-8")
    frontmatter, body, (pixels, links) = _split_report(text)
    stat = path.stat()

    def _text(key: str, default: str = "") -> str:
        value = frontmatter.get(key, default)
        return "" if value is None else str(value)

    def _string_list(key: str) -> list[str]:
        # New frontmatter writes these as YAML lists; old reports lack
        # the keys entirely, and a hand-edited report might hold a
        # single string. All three degrade to a list of strings.
        value = frontmatter.get(key)
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [str(item) for item in value]
        return [str(value)]

    message_id = frontmatter.get("MessageID")
    attachments = _string_list("Attachments")
    raw_file = _text("RawFile")
    eml_bytes = 0
    if raw_file:
        # The .eml sits beside its report; its size is catalogued
        # from disk, its hash trusted from frontmatter (written by
        # the same import/archive run that wrote the file).
        eml_candidate = path.parent / raw_file
        if eml_candidate.is_file():
            eml_bytes = eml_candidate.stat().st_size
    row = {
        "report_path": path.relative_to(root).as_posix(),
        "message_id": None if message_id is None else str(message_id),
        "brand": _text("Brand"),
        "sender": _text("Sender"),
        "subject": _text("Subject"),
        "date": _text("Date", "Unknown"),
        "date_utc": wallclock_to_epoch(_text("Date", "Unknown"), _text("Timezone")),
        "type": _text("Type"),
        "scope": _text("Scope"),
        "timezone": _text("Timezone"),
        "tracking_pixels": pixels,
        "tracking_links": links,
        "recipients_to": _text("To"),
        "recipients_cc": _text("Cc"),
        "labels": json.dumps(_string_list("Labels")),
        "attachment_count": len(attachments),
        "attachment_names": json.dumps(attachments),
        "attachment_paths": json.dumps(_string_list("AttachmentPaths")),
        "eml_path": raw_file,
        "eml_sha256": _text("RawSha256"),
        "eml_bytes": eml_bytes,
        "source_file": _text("SourceFile"),
        "in_reply_to": _text("InReplyTo"),
        "references_header": _text("References"),
        "reply_to": _text("ReplyTo"),
        "auth_results": _text("AuthenticationResults"),
        "urls": json.dumps(_string_list("Urls")),
        "domains": json.dumps(_string_list("Domains")),
        "ips": json.dumps(_string_list("IPs")),
        "attachment_sha256": json.dumps(_string_list("AttachmentSha256")),
        "mtime": stat.st_mtime,
        "size": stat.st_size,
    }
    return row, body


def _participants_for_row(row: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(report_path, bare address, role) for a message row.

    Bare addresses parsed from the formatted From/To/Cc strings the
    report carries, lowercased, one row per (address, role). Bcc is
    not in the report at all — the generator does not emit it — so
    participants cover from/to/cc only.
    """
    found: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for field, role in (
        ("sender", "from"),
        ("recipients_to", "to"),
        ("recipients_cc", "cc"),
    ):
        for _name, address in getaddresses([row.get(field, "") or ""]):
            address = address.strip().lower()
            if "@" not in address or (address, role) in seen:
                continue
            seen.add((address, role))
            found.append((row["report_path"], address, role))
    return found


def _write_message(
    connection: sqlite3.Connection, row: dict[str, Any], body: str
) -> None:
    """Insert (or re-insert) one message row and its participants.

    The FTS row is NOT written here: the search index is an
    external-content table, so it is rebuilt once at the end of a
    build or update (see ``_rebuild_fts``) instead of once per
    message. The body is stored on the ``messages`` row so the
    rebuild can read it.
    """
    connection.execute(
        "DELETE FROM messages WHERE report_path = ?", (row["report_path"],)
    )
    connection.execute(
        "DELETE FROM participants WHERE report_path = ?", (row["report_path"],)
    )
    connection.execute(
        """
        INSERT INTO messages (
            report_path, message_id, brand, sender, subject, body, date, date_utc,
            type, scope, timezone, tracking_pixels, tracking_links,
            recipients_to, recipients_cc, labels, attachment_count,
            attachment_names, attachment_paths, eml_path, eml_sha256,
            eml_bytes, source_file, in_reply_to,
            references_header, reply_to, auth_results,
            urls, domains, ips, attachment_sha256, mtime, size
        ) VALUES (
            :report_path, :message_id, :brand, :sender, :subject, :body, :date,
            :date_utc, :type, :scope, :timezone, :tracking_pixels,
            :tracking_links, :recipients_to, :recipients_cc, :labels,
            :attachment_count, :attachment_names, :attachment_paths,
            :eml_path, :eml_sha256, :eml_bytes, :source_file, :in_reply_to,
            :references_header, :reply_to, :auth_results,
            :urls, :domains, :ips, :attachment_sha256, :mtime, :size
        )
        """,
        {**row, "body": body},
    )
    connection.executemany(
        "INSERT INTO participants (report_path, address, role) VALUES (?, ?, ?)",
        _participants_for_row(row),
    )


def _as_int(value: Any) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _read_labels(root: Path) -> list[dict[str, Any]]:
    """Normalise ``labels.json`` rows, or [] when there is no inventory.

    The derived root is checked first (``derived/labels/labels.json``,
    the sibling of the exports dir), then the old location inside the
    exports dir, so an account that has not migrated yet still loads
    its inventory into the index — the fallback is logged.
    """
    import json

    new_path = default_derived_dir(root) / "labels" / "labels.json"
    old_path = root / "labels" / "labels.json"
    path = first_existing(new_path, old_path)
    if path is None:
        return []
    if path == old_path:
        logger.info(
            "Label inventory read from %s (old location); "
            "run `exports migrate` to move it to derived/",
            path,
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(data, list):
        return []
    rows = []
    for item in data:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "id": str(item.get("id", "")),
                "name": str(item.get("name", "")),
                "type": str(item.get("type", "")),
                "messages_total": _as_int(item.get("messagesTotal")),
                "messages_unread": _as_int(item.get("messagesUnread")),
            }
        )
    return rows


def count_labels_from_index(db_path: Path) -> dict[str, int] | None:
    """Count per-message labels from an index DB, or None if unusable.

    One ``json_each`` aggregation over the ``messages.labels`` column,
    so no report files are read. Returns None when the file is
    missing, is not a readable index, or has no labels column, so the
    caller can fall back to walking the reports.
    """
    if not db_path.is_file():
        return None
    try:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
        if "labels" not in columns:
            return None
        rows = connection.execute(
            "SELECT value, COUNT(*) FROM messages, json_each(messages.labels)"
            " WHERE json_valid(messages.labels) GROUP BY value ORDER BY value"
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    return {str(name): int(count) for name, count in rows}


def count_labels_from_reports(root: Path) -> tuple[dict[str, int], int]:
    """Count per-message labels by walking the reports under *root*.

    Parses each report's ``Labels`` frontmatter (the same parse the
    index build uses). Returns ``(counts, skipped)``; a report that
    cannot be read or parsed is skipped and counted, never fatal.
    """
    counts: dict[str, int] = {}
    skipped = 0
    for path in iter_report_paths(root):
        try:
            row, _body = _parse_report_file(path, root)
            labels = json.loads(row.get("labels", "[]"))
        except (OSError, ValueError):
            skipped += 1
            continue
        if not isinstance(labels, list):
            skipped += 1
            continue
        for label in labels:
            if isinstance(label, str) and label:
                counts[label] = counts.get(label, 0) + 1
    return counts, skipped


def _replace_labels_block(frontmatter: str, labels: list[str]) -> str | None:
    """Replace the ``Labels:`` block in *frontmatter* (no --- markers).

    Returns the new frontmatter text, or None when there is no
    ``Labels:`` key or its shape is not one the generator writes
    (inline ``[]`` / ``[a, b]`` / scalar, or a block list of ``- ``
    items at column 0). The replacement block is produced by
    ``yaml.safe_dump`` of a single-key dict, so labels that need
    quoting are quoted correctly.
    """
    lines = frontmatter.split("\n")
    start = next(
        (i for i, line in enumerate(lines) if line.startswith("Labels:")), None
    )
    if start is None:
        return None
    rest = lines[start][len("Labels:") :]
    if rest.strip():
        # Inline value: the block is just this line.
        end = start + 1
    else:
        # Block list: the following "- " lines at column 0, plus any
        # indented continuation lines of a multi-line item — a long
        # double-quoted label wraps onto indented lines, and stopping
        # at the first one leaves a stray line that breaks the YAML.
        end = start + 1
        while end < len(lines) and (
            lines[end].startswith("- ") or lines[end][:1] in (" ", "\t")
        ):
            end += 1
    block = yaml.safe_dump({"Labels": labels}, sort_keys=False).rstrip("\n")
    return "\n".join([*lines[:start], *block.split("\n"), *lines[end:]])


def _replace_brand_line(frontmatter: str, brand: str) -> str | None:
    """Replace the ``Brand:`` line in *frontmatter* (no --- markers).

    Returns the new frontmatter text, or None when there is no
    ``Brand:`` key or its value is not a single inline line (a block
    scalar's value lives on the following lines, so replacing just
    the ``Brand:`` line would leave a stray continuation behind).
    The replacement line is produced by ``yaml.safe_dump`` of a
    single-key dict, so a brand that needs quoting is quoted
    correctly. Everything else in the frontmatter is untouched.
    """
    lines = frontmatter.split("\n")
    start = next((i for i, line in enumerate(lines) if line.startswith("Brand:")), None)
    if start is None:
        return None
    if not lines[start][len("Brand:") :].strip():
        return None
    block = yaml.safe_dump({"Brand": brand}, sort_keys=False).rstrip("\n")
    return "\n".join([*lines[:start], *block.split("\n"), *lines[start + 1 :]])


def _restore_report(path: Path, original: str) -> None:
    """Best-effort restore after a failed repair write/verification."""
    with contextlib.suppress(OSError):
        write_text_atomic(path, original)


def _repair_one(
    path: Path, root: Path, dry_run: bool
) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
    """Repair one report's Labels; return (outcome, sample, failure).

    *outcome* is "changed", "unchanged", "skipped", or "failed".
    *sample* is a change record for the first five changes, else None.
    *failure* is a record with the report path and a reason, else None.
    A failure restores the original text, so the report is left
    mangled, never corrupted. This never raises: a single bad report
    must not kill a worker process.
    """
    rel = path.relative_to(root).as_posix()
    try:
        return _repair_one_inner(path, root, dry_run)
    except Exception as exc:  # noqa: BLE001 - a report must not kill the run
        return (
            "failed",
            None,
            {"report": rel, "reason": f"unexpected error: {type(exc).__name__}"},
        )


def _repair_one_inner(
    path: Path, root: Path, dry_run: bool
) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
    """The per-report repair; see :func:`_repair_one` for the contract."""
    from .mbox_parser import _unfold_header_value, parse_gmail_labels

    rel = path.relative_to(root).as_posix()
    try:
        row, _body = _parse_report_file(path, root)
        labels = json.loads(row.get("labels", "[]"))
    except (OSError, ValueError):
        return "skipped", None, None
    if not isinstance(labels, list):
        return "skipped", None, None
    # A stored label can carry a literal newline from a folded
    # header (e.g. "Category\n Updates"). Unfold it first, or
    # the CSV parse below treats the newline as the end of the
    # record and drops every label after it.
    unfolded = [_unfold_header_value(str(item)) for item in labels]
    repaired = parse_gmail_labels(", ".join(unfolded))
    # A merge (fewer items) means fragments joined back into
    # whole labels. Otherwise no quoted field was split apart:
    # either the labels are already correct, or a re-parse would
    # only split a label on an inner comma or strip its quotes
    # (joining correct labels does not round-trip through CSV).
    # Keep the unfolded labels; without this guard a second run
    # would corrupt what the first run fixed.
    final = repaired if len(repaired) < len(unfolded) else unfolded
    if final == labels:
        return "unchanged", None, None
    sample = {"report": rel, "old": labels, "new": final}
    if dry_run:
        return "changed", sample, None
    try:
        original = path.read_text(encoding="utf-8")
    except OSError:
        return "skipped", None, None
    if not original.startswith("---\n"):
        return "skipped", None, None
    closing = original.find("\n---\n", 4)
    if closing == -1:
        return "skipped", None, None
    new_frontmatter = _replace_labels_block(original[4:closing], final)
    if new_frontmatter is None:
        return "skipped", None, None
    new_text = original[:4] + new_frontmatter + original[closing:]
    try:
        write_text_atomic(path, new_text)
        check_row, _check_body = _parse_report_file(path, root)
        check_labels = json.loads(check_row.get("labels", "[]"))
    except (OSError, ValueError):
        _restore_report(path, original)
        return (
            "failed",
            None,
            {
                "report": rel,
                "reason": "write or verification read failed",
            },
        )
    if check_labels != final:
        _restore_report(path, original)
        return (
            "failed",
            None,
            {
                "report": rel,
                "reason": "verification mismatch: re-parsed labels differ",
            },
        )
    return "changed", sample, None


def _repair_chunk(
    job: tuple[list[Path], Path, bool],
) -> tuple[dict[str, int], list[dict[str, Any]], list[dict[str, Any]]]:
    """Repair one batch of reports; returns (counts, samples, failures)."""
    paths, root, dry_run = job
    counts = {"checked": 0, "changed": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    samples: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for path in paths:
        outcome, sample, failure = _repair_one(path, root, dry_run)
        counts["checked"] += 1
        counts[outcome] += 1
        if sample is not None and len(samples) < 5:
            samples.append(sample)
        if failure is not None:
            failures.append(failure)
    return counts, samples, failures


def repair_report_labels(
    root: Path,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    progress: Callable[[int, int], None] | None = None,
    workers: int = 1,
) -> dict[str, Any]:
    """Repair CSV-mangled Labels in the reports under *root*.

    Each report's Labels list is the fragments of one X-Gmail-Labels
    header, split on "," by the pre-2.26.0 parser; joining them with
    ", " recovers the header, and re-parsing it gives the correct
    labels. A report is rewritten only when the re-parse differs, and
    only its Labels block changes — the rest of the file stays
    byte-identical, the write is atomic, and the rewritten file is
    re-parsed to verify before it counts as changed. A failed
    verification restores the original text. ``progress`` gets
    ``(done, total)`` once up front and then every 1,000 checked
    reports, so a long run never sits silent. Returns counts plus up
    to five sample changes (report path, old labels, new labels) and
    every failed report (path and reason). With ``workers`` > 1 the
    reports are repaired in worker processes, in batches of
    ``_PARSE_BATCH``; a pool that cannot be created falls back to
    sequential repair. A worker failure aborts the run, leaving the
    repaired prefix in place — the repair is idempotent, so a re-run
    completes it.
    """
    counts = {"checked": 0, "changed": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    samples: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    # Materialised once: the total is what makes the progress
    # meaningful, and a limit caps it.
    paths = list(iter_report_paths(root))
    if limit is not None:
        paths = paths[:limit]
    total = len(paths)
    if progress is not None:
        progress(0, total)

    def _merge(
        chunk_counts: dict[str, int],
        chunk_samples: list[dict[str, Any]],
        chunk_failures: list[dict[str, Any]],
    ) -> None:
        for key, value in chunk_counts.items():
            counts[key] += value
        for sample in chunk_samples:
            if len(samples) < 5:
                samples.append(sample)
        failures.extend(chunk_failures)

    if workers > 1:
        pool = None
        try:
            pool = ProcessPoolExecutor(max_workers=workers)
        except (OSError, RuntimeError):
            pool = None
        if pool is not None:
            with pool:
                jobs = [
                    (paths[i : i + _PARSE_BATCH], root, dry_run)
                    for i in range(0, total, _PARSE_BATCH)
                ]
                done = 0
                reported = 0
                for chunk_counts, chunk_samples, chunk_failures in pool.map(
                    _repair_chunk, jobs
                ):
                    _merge(chunk_counts, chunk_samples, chunk_failures)
                    done += chunk_counts["checked"]
                    if progress is not None and done // 1000 > reported // 1000:
                        progress(done, total)
                        reported = done
            return {**counts, "samples": samples, "failures": failures}
    done = 0
    for done, path in enumerate(paths, start=1):
        outcome, sample, failure = _repair_one(path, root, dry_run)
        counts["checked"] += 1
        counts[outcome] += 1
        if sample is not None and len(samples) < 5:
            samples.append(sample)
        if failure is not None:
            failures.append(failure)
        if progress is not None and done % 1000 == 0:
            progress(done, total)
    return {**counts, "samples": samples, "failures": failures}


def _read_events(root: Path) -> list[dict[str, str]]:
    """Read every ``events.csv`` under ``calendar/events/``."""
    import csv

    events: list[dict[str, str]] = []
    events_root = root / "calendar" / "events"
    if not events_root.is_dir():
        return events
    for path in sorted(events_root.rglob("events.csv")):
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                events.append(
                    {
                        "calendar": path.parent.name,
                        "name": row.get("Event Name", "") or "",
                        "start": row.get("Start Time", "") or "",
                        "end": row.get("End Time", "") or "",
                        "description": row.get("Description", "") or "",
                        "location": row.get("Location", "") or "",
                        "status": row.get("Status", "") or "",
                        "creator": row.get("Creator Email", "") or "",
                        "organizer": row.get("Organizer Email", "") or "",
                        "attendees": row.get("Attendees", "") or "",
                    }
                )
    return events


def _refresh_labels_events(
    connection: sqlite3.Connection, root: Path
) -> tuple[int, int]:
    """Replace the labels/events tables from the current export files.

    These files are small, so a full refresh is cheaper than a manifest
    diff — and it means a deleted inventory row actually disappears.
    """
    connection.execute("DELETE FROM labels")
    connection.execute("DELETE FROM events")
    labels = _read_labels(root)
    connection.executemany(
        "INSERT INTO labels (id, name, type, messages_total, messages_unread)"
        " VALUES (:id, :name, :type, :messages_total, :messages_unread)",
        labels,
    )
    events = _read_events(root)
    connection.executemany(
        "INSERT INTO events (calendar, name, start, end, description,"
        " location, status, creator, organizer, attendees)"
        " VALUES (:calendar, :name, :start, :end, :description, :location,"
        " :status, :creator, :organizer, :attendees)",
        events,
    )
    return len(labels), len(events)


def _require_exports_dir(exports_dir: Path | str) -> Path:
    root = Path(exports_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"No exports directory: {root}")
    return root


def _parse_report_batch(
    job: tuple[list[Path], Path],
) -> list[tuple[dict[str, Any], str]]:
    """Parse one batch of reports (worker entry point for parallel builds).

    Module-level so it is picklable for the process pool (spawn on
    Windows re-imports this module in each worker).
    """
    batch, root = job
    return [_parse_report_file(path, root) for path in batch]


def _index_paths(
    connection: sqlite3.Connection,
    paths: list[Path],
    root: Path,
    *,
    progress: Callable[[int, int], None] | None = None,
    workers: int = 1,
    brands: dict[str, str] | None = None,
) -> int:
    """Parse *paths* and write them to *connection*, in file order.

    ``progress`` gets ``(done, total)`` once up front and then every
    1,000 written reports. The database is committed every 1,000
    written reports (see ``_COMMIT_EVERY``), so a killed run leaves a
    valid partial index that ``index update`` can complete — the
    caller still commits at the end for the final interval. With
    ``workers`` > 1, parsing runs in worker processes while this
    process writes (SQLite has a single writer); a pool that cannot
    be created falls back to sequential parsing. A worker failure
    aborts the run, leaving the committed prefix in place. When the
    frontmatter Brand is empty or the ``Individual`` fallback, the
    brand is derived from the sender via *brands* (explicit mappings
    win, otherwise the registrable domain) — so the viewer's brand
    filter improves for reports imported before the derivation
    existed, without moving any files.
    """
    total = len(paths)
    if progress is not None:
        progress(0, total)
    written = 0
    brands = load_brands(None) if brands is None else brands

    def _write(parsed: list[tuple[dict[str, Any], str]]) -> None:
        nonlocal written
        for row, body in parsed:
            if row.get("brand") in ("", "Individual"):
                row["brand"] = resolve_brand_from_map(row.get("sender", ""), brands)
            _write_message(connection, row, body)
            written += 1
            if progress is not None and written % _PROGRESS_EVERY == 0:
                progress(written, total)
            if written % _COMMIT_EVERY == 0:
                connection.commit()

    if workers > 1:
        pool = None
        try:
            pool = ProcessPoolExecutor(max_workers=workers)
        except (OSError, RuntimeError):
            pool = None
        if pool is not None:
            with pool:
                jobs = [
                    (paths[i : i + _PARSE_BATCH], root)
                    for i in range(0, total, _PARSE_BATCH)
                ]
                for batch_rows in pool.map(_parse_report_batch, jobs):
                    _write(batch_rows)
            return written
    for path in paths:
        _write([_parse_report_file(path, root)])
    return written


def _rebuild_fts(connection: sqlite3.Connection) -> None:
    """Rebuild the search index from ``messages`` in one bulk pass.

    The FTS table is external-content, so it holds only the index —
    the text lives in ``messages.body``. Rebuilding re-reads every
    message and re-tokenizes it in a single C-level pass, which is
    several times faster than one FTS insert per message through
    Python (measured 6.6× on 2,000 reports with 5 KB bodies).
    """
    connection.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")


def _fts_complete(connection: sqlite3.Connection) -> bool:
    """True when the search index was rebuilt after the last message write.

    This is an explicit flag in ``meta``, not a row count: for an
    external-content FTS table ``COUNT(*)`` reads through to the
    content table, so it reports the message count even when the
    index entries are gone. A build killed during its rebuild leaves
    the flag unset (or ``"0"``), so the next update notices and
    repairs the index.
    """
    row = connection.execute(
        "SELECT value FROM meta WHERE key = 'fts_complete'"
    ).fetchone()
    return row is not None and row[0] == "1"


def _set_fts_complete(connection: sqlite3.Connection, complete: bool) -> None:
    """Record whether the search index matches ``messages``."""
    connection.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('fts_complete', ?)",
        ("1" if complete else "0",),
    )


def _store_home_summary(connection: sqlite3.Connection) -> None:
    """Cache the home page aggregates in ``meta``.

    The home page only shows counts and a date range, but computing
    them live is two full-table aggregations on every load — and the
    expression wrappers (``NULLIF``, ``date(...)``, ``CASE WHEN``)
    defeat the indexes, so each load scans the whole messages table
    (whose body column makes that expensive at 300k rows). Computing
    them once here, while the index is already being written, makes
    the home page a single-row lookup. The summary is exactly as
    fresh as the index itself, since both are rewritten by
    build/update. The day definition matches the viewer's: the epoch
    when the table has it, else the wall-clock date string.
    """
    has_epoch = any(
        row[1] == "date_utc"
        for row in connection.execute("PRAGMA table_info(messages)")
    )
    if has_epoch:
        day = "COALESCE(date(date_utc, 'unixepoch'), 'Undated')"
    else:
        day = "COALESCE(NULLIF(substr(date, 1, 10), 'Unknown'), 'Undated')"
    reports, senders, brands = connection.execute(
        "SELECT COUNT(*), COUNT(DISTINCT NULLIF(sender, '')),"
        " COUNT(DISTINCT NULLIF(brand, '')) FROM messages"
    ).fetchone()
    days, oldest, newest = connection.execute(
        f"SELECT COUNT(DISTINCT {day}),"
        f" MIN(CASE WHEN {day} != 'Undated' THEN {day} END),"
        f" MAX(CASE WHEN {day} != 'Undated' THEN {day} END) FROM messages"
    ).fetchone()
    summary = {
        "reports": int(reports),
        "senders": int(senders),
        "brands": int(brands),
        "days": int(days),
        "oldest": str(oldest or ""),
        "newest": str(newest or ""),
    }
    connection.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('home_summary', ?)",
        (json.dumps(summary),),
    )


def build_index(
    exports_dir: Path | str,
    db_path: Path | str | None = None,
    *,
    progress: Callable[[int, int], None] | None = None,
    workers: int = 1,
    brands: dict[str, str] | None = None,
) -> dict[str, int]:
    """Full rebuild: drop every table and re-index all of ``exports/``.

    ``progress``, when given, is called with ``(done, total)`` once
    up front (so the caller can show the scale immediately) and then
    every 1,000 written reports. With ``workers`` > 1, parsing runs
    in worker processes while this process writes. The database is
    committed every 1,000 reports, so a killed build leaves a valid
    partial index that ``index update`` can complete.
    """
    root = _require_exports_dir(exports_dir)
    db = Path(db_path) if db_path is not None else default_db_path(root)
    connection = _connect(db)
    try:
        for table in (
            "messages",
            "messages_fts",
            "participants",
            "labels",
            "events",
            "meta",
        ):
            connection.execute(f"DROP TABLE IF EXISTS {table}")
        _create_schema(connection)
        # Materialised once: the total is what makes the progress
        # meaningful (a count alone does not say how far along it is).
        paths = list(iter_report_paths(root))
        messages = _index_paths(
            connection, paths, root, progress=progress, workers=workers, brands=brands
        )
        _rebuild_fts(connection)
        _set_fts_complete(connection, True)
        labels, events = _refresh_labels_events(connection, root)
        _store_home_summary(connection)
        connection.commit()
    finally:
        connection.close()
    return {"messages": messages, "labels": labels, "events": events}


def _rederive_brands(
    connection: sqlite3.Connection,
    brands: dict[str, str] | None,
) -> int:
    """Re-derive the brand for rows stored as empty or ``Individual``.

    The manifest only re-parses new or changed reports, so a new
    brands file would otherwise never reach the rows already in the
    index. This pass recomputes the brand from each such row's sender
    via *brands* (explicit mappings win, otherwise the registrable
    domain, or the sender name for an infrastructure domain) and
    updates the rows that change. Rows with an explicit brand are
    untouched, and the brand is not part of the FTS index, so no FTS
    rebuild follows. Returns the number of rows updated.
    """
    brands = load_brands(None) if brands is None else brands
    rows = connection.execute(
        "SELECT report_path, sender, brand FROM messages"
        " WHERE brand = '' OR brand = 'Individual'"
    ).fetchall()
    changed = 0
    for report_path, sender, brand in rows:
        derived = resolve_brand_from_map(sender, brands)
        if derived != brand:
            connection.execute(
                "UPDATE messages SET brand = ? WHERE report_path = ?",
                (derived, report_path),
            )
            changed += 1
    return changed


def update_index(
    exports_dir: Path | str,
    db_path: Path | str | None = None,
    *,
    progress: Callable[[int, int], None] | None = None,
    workers: int = 1,
    brands: dict[str, str] | None = None,
) -> dict[str, int]:
    """Manifest-checked update: re-parse only new, changed, or gone files.

    With no database (or a schema mismatch) this is just a full build.
    ``mtime`` + ``size`` is the change signal: a report edited in place
    with identical size and mtime would be missed until a full rebuild,
    which is the documented trade-off of a manifest over hashing.

    ``progress``, when given, is called with ``(done, total)`` once up
    front and then every 1,000 parsed reports, where ``total`` is the
    number of reports that actually need parsing (added + updated) —
    the manifest stat walk and the deletions are fast and unreported.
    ``workers`` parallelises the parsing the same way as the build.
    """
    root = _require_exports_dir(exports_dir)
    db = Path(db_path) if db_path is not None else default_db_path(root)
    if not db.exists():
        counts = build_index(
            root, db, progress=progress, workers=workers, brands=brands
        )
        return {
            "added": counts["messages"],
            "updated": 0,
            "removed": 0,
            "brands": 0,
            **counts,
        }
    connection = _connect(db)
    try:
        if not _schema_ok(connection):
            connection.close()
            counts = build_index(
                root, db, progress=progress, workers=workers, brands=brands
            )
            return {
                "added": counts["messages"],
                "updated": 0,
                "removed": 0,
                "brands": 0,
                **counts,
            }
        # The schema is current, but a newer release may have added
        # indexes; creating them is idempotent, so an update picks
        # them up without a full rebuild.
        _create_schema(connection)
        stored = {
            row["report_path"]: (row["mtime"], row["size"])
            for row in connection.execute(
                "SELECT report_path, mtime, size FROM messages"
            )
        }
        current: dict[str, tuple[float, int]] = {}
        for path in iter_report_paths(root):
            stat = path.stat()
            current[path.relative_to(root).as_posix()] = (stat.st_mtime, stat.st_size)
        removed = 0
        for report_path in stored:
            if report_path not in current:
                connection.execute(
                    "DELETE FROM messages WHERE report_path = ?", (report_path,)
                )
                connection.execute(
                    "DELETE FROM participants WHERE report_path = ?",
                    (report_path,),
                )
                removed += 1
        # The to-parse list first: its length is the total the
        # progress callback reports against.
        to_parse = [
            report_path
            for report_path, (mtime, size) in current.items()
            if report_path not in stored or stored[report_path] != (mtime, size)
        ]
        added = sum(1 for report_path in to_parse if report_path not in stored)
        updated = len(to_parse) - added
        _index_paths(
            connection,
            [root / report_path for report_path in to_parse],
            root,
            progress=progress,
            workers=workers,
            brands=brands,
        )
        # A new brands file only reaches rows the manifest re-parses,
        # so re-derive the brand for the rows stored as empty or
        # Individual — that is how a regenerated brands.json takes
        # effect without a full rebuild.
        brands_rederived = _rederive_brands(connection, brands)
        labels, events = _refresh_labels_events(connection, root)
        # The search index is rebuilt, not patched: anything changed
        # makes the old index stale, and a missing or "0" flag means a
        # build was killed during its rebuild. A no-change update
        # with a complete index skips it.
        if added + updated + removed > 0 or not _fts_complete(connection):
            _rebuild_fts(connection)
            _set_fts_complete(connection, True)
        _store_home_summary(connection)
        connection.commit()
        total = connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    finally:
        connection.close()
    return {
        "added": added,
        "updated": updated,
        "removed": removed,
        "messages": total,
        "labels": labels,
        "events": events,
        "brands": brands_rederived,
    }


def _fts_query(user_query: str) -> str | None:
    """Turn free text into a safe FTS5 query, or None when it has no terms.

    Only word characters survive, so FTS5 operators, quotes, and
    injection attempts in the search box are dropped rather than
    interpreted — including the bare-word operators AND, OR, NOT, and
    NEAR, which ``\\w+`` alone would have let through. Surviving terms
    are ANDed (FTS5's default for bare terms); phrase search is not
    offered in this version.
    """
    tokens = [
        token
        for token in re.findall(r"\w+", user_query, re.UNICODE)
        if token.upper() not in ("AND", "OR", "NOT", "NEAR")
    ]
    if not tokens:
        return None
    return " ".join(tokens)


def _require_db(db_path: Path) -> Path:
    if not db_path.exists():
        raise FileNotFoundError(
            f"No index found: {db_path} (run `gmail-toolkit index build` first)"
        )
    return db_path


def _like_escape(value: str) -> str:
    """Escape ``%``, ``_``, and ``\\`` for a SQL LIKE pattern."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _json_value_condition(column: str, value: str) -> tuple[str, str]:
    """Match one exact value inside a JSON list column.

    The value is stored as a quoted JSON string, so the LIKE pattern
    includes the quotes: ``"evil.com"`` matches, ``"not-evil.com"``
    does not.
    """
    return (
        f"m.{column} LIKE ? ESCAPE '\\'",
        f'%"{_like_escape(value)}"%',
    )


def search_index(
    db_path: Path | str,
    query: str = "",
    *,
    brand: str | None = None,
    sender: str | None = None,
    domain: str | None = None,
    ip: str | None = None,
    url: str | None = None,
    sha: str | None = None,
    tag: str | None = None,
    participant: str | None = None,
    label: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """FTS5 search over brand/sender/subject/body, best matches first.

    The indicator filters match one exact value in a message's
    indicator lists and can be used on their own (no search terms) to
    pivot: all messages linking to a domain, carrying an IP, holding
    an exact URL, or holding an attachment hash. ``sha`` also matches
    a hash prefix. ``tag`` matches messages carrying that tag in the
    sidecar tags database (``tags.db`` next to this index); with no
    tags database, no message can match. ``participant`` matches
    messages involving that bare address in any role (from, to, cc).
    ``label`` matches messages carrying that Gmail label (the
    ``Labels`` frontmatter, stored as a JSON list): an exact label,
    so ``Work`` does not match ``Homework`` — and ASCII
    case-insensitive, so ``inbox`` matches ``INBOX``. Like the
    indicator filters, it can be used on its own to pivot.
    Without search terms or any filter, no rows match. Filter-only
    searches order by the message instant (``date_utc``), most recent
    first, unknown dates last — not by wall-clock string, so
    cross-timezone ordering is correct.
    """
    db = _require_db(Path(db_path))
    fts = _fts_query(query) if query else None
    conditions: list[str] = []
    params: list[Any] = []
    tags_db: Path | None = None
    tag_param: str | None = None
    if tag is not None:
        tag_param = tag.strip()
        if not tag_param:
            return []
        tags_db = db.parent / "tags.db"
        if not tags_db.is_file():
            return []

    def _add(condition: str, value: Any) -> None:
        conditions.append(condition)
        params.append(value)

    if brand:
        _add("m.brand = ?", brand)
    if sender:
        _add("m.sender LIKE ? ESCAPE '\\'", f"%{_like_escape(sender)}%")
    if domain:
        condition, value = _json_value_condition("domains", domain.lower())
        _add(condition, value)
    if ip:
        condition, value = _json_value_condition("ips", ip)
        _add(condition, value)
    if url:
        condition, value = _json_value_condition("urls", url)
        _add(condition, value)
    if sha:
        # The hash sits inside a "name (sha256: <hex>)" string, so a
        # substring match is the right one — and a hash prefix matches.
        _add(
            "m.attachment_sha256 LIKE ? ESCAPE '\\'",
            f"%{_like_escape(sha.lower())}%",
        )
    if tag_param is not None:
        # Tags live in a sidecar database, not the index: the tag
        # column is COLLATE NOCASE, so either spelling matches.
        _add(
            "m.report_path IN (SELECT report_path FROM tags.annotations WHERE tag = ?)",
            tag_param,
        )
    if participant:
        # Addresses are lowercased at index time, so the lookup is
        # case-insensitive. Any role: from, to, or cc.
        _add(
            "m.report_path IN (SELECT report_path FROM participants WHERE address = ?)",
            participant.strip().lower(),
        )
    if label and label.strip():
        # Labels are stored as a JSON list; the quoted-LIKE match is
        # an exact value, so "Work" does not match "Homework". LIKE
        # is ASCII case-insensitive, so "inbox" matches "INBOX".
        condition, value = _json_value_condition("labels", label.strip())
        _add(condition, value)

    columns = (
        "SELECT m.report_path, m.message_id, m.brand, m.sender, m.subject,"
        " m.date, m.type, m.scope,"
    )
    connection = _connect(db)
    try:
        if tags_db is not None:
            connection.execute("ATTACH DATABASE ? AS tags", (str(tags_db),))
        if fts is not None:
            sql = (
                columns + " snippet(messages_fts, 3, '«', '»', '…', 24) AS snippet"
                " FROM messages_fts"
                " JOIN messages m ON m.rowid = messages_fts.rowid"
                " WHERE messages_fts MATCH ?"
            )
            query_params: list[Any] = [fts, *params]
            if conditions:
                sql += " AND " + " AND ".join(conditions)
            sql += " ORDER BY bm25(messages_fts) LIMIT ?"
            query_params.append(limit)
            return [dict(row) for row in connection.execute(sql, query_params)]
        if not conditions:
            return []
        sql = (
            columns
            + " NULL AS snippet FROM messages m WHERE "
            + " AND ".join(conditions)
            # date_utc is the instant; NULLs sort last in DESC, so
            # unknown dates land after every dated message.
            + " ORDER BY m.date_utc DESC LIMIT ?"
        )
        return [dict(row) for row in connection.execute(sql, [*params, limit])]
    finally:
        connection.close()


def index_stats(db_path: Path | str) -> dict[str, Any]:
    """Totals and breakdowns for the ``index stats`` command."""
    db = _require_db(Path(db_path))
    connection = _connect(db)
    try:
        messages = connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        labels = connection.execute("SELECT COUNT(*) FROM labels").fetchone()[0]
        events = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]

        def _breakdown(column: str) -> list[tuple[str, int]]:
            return [
                (str(row[0]), int(row[1]))
                for row in connection.execute(
                    f"SELECT {column}, COUNT(*) FROM messages"
                    f" GROUP BY {column} ORDER BY COUNT(*) DESC"
                )
            ]

        tracking = connection.execute(
            "SELECT COALESCE(SUM(tracking_pixels), 0),"
            " COALESCE(SUM(tracking_links), 0) FROM messages"
        ).fetchone()
        top_senders = [
            (str(row[0]), int(row[1]))
            for row in connection.execute(
                "SELECT sender, COUNT(*) FROM messages WHERE sender != ''"
                " GROUP BY sender ORDER BY COUNT(*) DESC LIMIT 10"
            )
        ]

        def _top_json(column: str) -> tuple[list[tuple[str, int]], int]:
            """Top 10 values of a JSON-list column, plus how many distinct
            values there are. Counted in Python: the values live inside
            JSON text, so SQL GROUP BY cannot see them. Ties break
            alphabetically, so the order does not depend on row order."""
            counter: Counter[str] = Counter()
            for (raw,) in connection.execute(f"SELECT {column} FROM messages"):
                try:
                    values = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if isinstance(values, list):
                    counter.update(str(value) for value in values)
            ranked = sorted(counter.items(), key=lambda item: (-item[1], item[0]))
            return ranked[:10], len(counter)

        top_domains, unique_domains = _top_json("domains")
        top_ips, unique_ips = _top_json("ips")
        span = connection.execute(
            "SELECT MIN(date), MAX(date) FROM messages WHERE date != 'Unknown'"
        ).fetchone()
        return {
            "messages": messages,
            "labels": labels,
            "events": events,
            "by_brand": _breakdown("brand"),
            "by_type": _breakdown("type"),
            "by_scope": _breakdown("scope"),
            "tracking_pixels": int(tracking[0]),
            "tracking_links": int(tracking[1]),
            "top_senders": top_senders,
            "top_domains": top_domains,
            "top_ips": top_ips,
            "unique_domains": unique_domains,
            "unique_ips": unique_ips,
            "date_span": (span[0], span[1]),
        }
    finally:
        connection.close()


def sender_domain_counts(db_path: Path | str) -> list[tuple[str, int]]:
    """Sender domain -> message count, from the index (read-only).

    Returns [] when there is no index or it is not usable. The domain
    is extracted from each report's sender; senders without a usable
    address are skipped. Sorted by count descending, then domain.
    """
    from .branding import extract_domain

    db = Path(db_path)
    if not db.is_file():
        return []
    try:
        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = connection.execute("SELECT sender FROM messages").fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    counts: Counter[str] = Counter()
    for (sender,) in rows:
        domain = extract_domain(sender or "")
        if domain:
            counts[domain] += 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))
