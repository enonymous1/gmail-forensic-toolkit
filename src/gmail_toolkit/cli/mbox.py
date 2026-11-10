"""Import a Google Takeout ``.mbox`` file as forensic Markdown reports.

The offline counterpart to ``archive contact``: instead of the Gmail
API it reads a Takeout archive, parses each message with
``mbox_parser`` (adapted from the companion mbox-explorer project), and
writes the same forensic Markdown reports into the same
``exports/<Brand>/<Sender>/`` layout, so the read-only viewer browses
them without knowing which source produced them.

Import contract, mirroring the explorer's ingester:
- Duplicates are skipped: the Message-ID header is the dedupe key, and
  a message already present in the destination sender directory (from
  an earlier import) is skipped too, so re-running an import is safe.
  Messages without a Message-ID get a deterministic ``mbox-<hash>`` id
  derived from sender, subject, date, and body, so re-runs dedupe them
  as well.
- A malformed message is counted and skipped, never fatal: one bad
  message must not abort a multi-gigabyte import.
- Attachments are metadata only (filename, type, size, appended to the
  report). Attachment bytes are never extracted.
- No ``SourceFiles/`` cache is written: the ``.mbox`` file itself is
  the source of truth, so re-importing is the rebuild path and
  ``restore rebuild`` does not apply to mbox imports.
- ``preview`` scans a file without writing anything (counts, date
  span, top senders, new-vs-duplicate breakdown), and ``import
  --dry-run`` runs the import logic with writes disabled, so a large
  Takeout can be scoped before committing to it. The preview scan is
  shallow by default (headers and MIME structure only, raw sizes
  estimated from the file, messages without a Message-ID not checked
  against the exports); ``--full`` parses every message for exact
  sizes and fallback ids.
- Every real import writes a checkpoint (``import-checkpoint-
  <hash>.json`` in the exports dir) every 1,000 messages, deleted
  when the run reads the whole file. ``import --resume`` continues
  from it, skipping already-processed messages without re-fetching
  or re-parsing them; the checkpoint is only trusted when the .mbox
  is unchanged, and resume assumes the exports dir is untouched
  since the interrupted run. Imports from a Takeout .zip never get a
  checkpoint and cannot be resumed (extract the .mbox first).
- Each imported message's structured indicators (URLs, domains, IPs,
  attachment SHA-256) are extracted stdlib-only from its bodies,
  headers, and attachment bytes, and recorded in the report
  frontmatter (``Urls``/``Domains``/``IPs``/``AttachmentSha256``)
  and in the journal's per-attachment records, so they are pivotable
  in the index without re-reading the ``.mbox``.
- The path argument may be a single .mbox file, a directory, or a
  Takeout .zip: a directory is scanned recursively for .mbox files
  and for .zip files holding .mbox entries, and a .mbox inside a zip
  is extracted to a temporary directory for the run. With several
  matches you choose one at a prompt (terminal only); without a
  terminal the command fails listing the matches. Imported reports
  record the source as the path given, or ``zip!entry`` for an entry
  (never the temporary path).
- Long runs report progress to stderr, so stdout stays clean: the
  resolved source and size print first, zip extraction reports its
  size and progress every 256 MB (extraction streams in 1 MB chunks,
  never loading the whole .mbox into memory), and the scan reports
  every 1,000 messages. ``import --quiet`` suppresses the scan
  progress along with the per-message lines.
- ``import --log`` appends one JSON record per message outcome (plus
  a summary record) to a journal file, so errors and skips survive
  the terminal. ``verify`` re-streams a file and reconciles it
  against the reports, listing Message-IDs in the file with no
  report — the back-check that proves an import completed.
- With ``--save-eml``, each newly imported message's raw bytes are
  saved beside its report as ``<stem>.eml``, with the filename and
  SHA-256 recorded in frontmatter and in the journal; without it, no
  raw bytes are kept. ``verify`` checks a saved ``.eml`` exists and
  its hash matches. ``preview`` reports the total raw size, so the
  job can be sized first.
- Imported reports carry the metadata the source message carried:
  recipients, Gmail labels, threading and authentication headers,
  the source Takeout file, and attachment names, in frontmatter.
  With ``--extract-attachments``, attachment bytes are extracted
  beside their report (see below); without it, only metadata is
  recorded and bytes are never written.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sys
import tempfile
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from typing import NoReturn, cast

import typer

from ..branding import load_brands, resolve_brand, resolve_brand_from_map
from ..dates import parse_date_header
from ..indicators import extract_indicators, sha256_hex
from ..mbox_parser import (
    AttachmentMeta,
    ParsedMboxMessage,
    _first_address,
    _format_addresses,
    decode_header_value,
    decode_payload,
    iter_mbox,
    parse_gmail_labels,
    parse_message,
)
from ..parallel_import import import_parallel
from ..paths import (
    ensure_directory,
    get_base_filename,
    get_sender_directory,
    next_available_path,
    sanitize_filename,
    sender_directory_path,
    write_bytes_atomic,
    write_text_atomic,
)
from ..process_email import (
    EmailData,
    fallback_message_id,
    generate_forensic_markdown,
    read_report_frontmatter,
)
from .validators import positive_int_callback

app = typer.Typer(help="Import messages from a Google Takeout .mbox file.")

_MESSAGE_ID_RE = re.compile(r"^MessageID:\s*['\"]?(\S+?)['\"]?\s*$", re.MULTILINE)


def _warn_missing_brands(brands_path: Path | None) -> None:
    if brands_path is not None and not Path(brands_path).exists():
        # Same contract as archive_contact: say so, then fall back to
        # the built-in brands (load_brands' behaviour) instead of failing.
        typer.echo(
            f"Warning: brands file not found: {brands_path}; using built-in defaults."
        )


class _DedupeTracker:
    """One dedupe implementation shared by import and preview.

    A message is a duplicate when its id was already seen in this run
    or is already present in its destination sender directory (from an
    earlier import). The existing-directory scan is cached per directory
    for the run, so a large file does not re-read every report per
    message. The same scan backs ``report_path`` for verify's .eml
    checks.
    """

    def __init__(self, exports_dir: Path) -> None:
        self.exports_dir = exports_dir
        self.seen: set[str] = set()
        self.paths_by_dir: dict[Path, dict[str, Path]] = {}

    def is_duplicate(self, message_id: str, sender_dir: Path) -> bool:
        return self.status(message_id, sender_dir) != "missing"

    def status(self, message_id: str, sender_dir: Path) -> str:
        """Classify *message_id*: ``seen``, ``imported``, or ``missing``.

        ``seen`` means already encountered in this run, ``imported``
        means already present in the destination directory from an
        earlier run, ``missing`` means neither. Import and preview
        only need the duplicate question; verify needs all three.
        """
        if message_id in self.seen:
            return "seen"
        self.seen.add(message_id)
        existing = self.paths_by_dir.setdefault(
            sender_dir, _report_paths_by_id(sender_dir)
        )
        return "imported" if message_id in existing else "missing"

    def report_path(self, message_id: str, sender_dir: Path) -> Path | None:
        """Report file holding *message_id* in *sender_dir*, if any."""
        return self.paths_by_dir.setdefault(
            sender_dir, _report_paths_by_id(sender_dir)
        ).get(message_id)


def _body_hash(parsed: ParsedMboxMessage) -> str:
    """Full-body hash, for telling true duplicates from collisions.

    The fallback id hashes only sender, subject, date header, and the
    first 1,000 plain characters, so two different messages can share
    one. Comparing full-body hashes separates a true duplicate
    (identical body) from a collision (same id, different body).
    """
    material = f"{parsed.body_plain}\n{parsed.body_html}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _fallback_id(parsed: ParsedMboxMessage) -> str:
    """Deterministic id for a message without a Message-ID header.

    The shared helper in :mod:`gmail_toolkit.process_email`, so the
    live path computes the same id for the same message and the two
    dedupe against each other. It hashes only sender, subject, date
    header, and the first 1,000 plain characters, so two different
    messages can share one; comparing full-body hashes separates a
    true duplicate (identical body) from a collision (same id,
    different body).
    """
    return fallback_message_id(
        parsed.sender, parsed.subject, parsed.date_header, parsed.body_plain
    )


def _report_paths_by_id(sender_dir: Path) -> dict[str, Path]:
    """Map MessageID -> report file for a sender directory's reports."""
    paths: dict[str, Path] = {}
    if not sender_dir.is_dir():
        return paths
    for path in sender_dir.glob("*.md"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if not text.startswith("---\n"):
            continue
        closing = text.find("\n---\n", 4)
        if closing == -1:
            continue
        match = _MESSAGE_ID_RE.search(text[4:closing])
        if match:
            paths.setdefault(match.group(1), path)
    return paths


def _sha256_file(path: Path) -> str:
    """SHA-256 of a file's bytes, streamed so a large .eml stays cheap."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _to_email_data(parsed: ParsedMboxMessage, message_id: str) -> EmailData:
    """Map a parsed mbox message onto the forensic pipeline's shape."""
    return {
        "id": message_id,
        "gmail_id": None,
        "subject": parsed.subject or "(No Subject)",
        "sender": parsed.sender or "Unknown Sender",
        "date": parsed.date,
        "body_html": parsed.body_html,
        "body_plain": parsed.body_plain,
        "headers": parsed.headers,
        # No API payload exists for an mbox message, and no SourceFiles
        # cache is written for imports (see the module docstring), so
        # this stays empty rather than pretending to be a payload.
        "raw_json": {},
    }


def _attachments_section(
    attachments: list[AttachmentMeta],
    extracted: list[str | None] | None = None,
) -> str:
    """Markdown section recording attachment metadata.

    With ``extracted`` (one relative path per attachment, or None),
    each line also says where the bytes went; without it the section
    states plainly that files were not extracted.
    """
    lines = [
        "",
        "## Attachments",
        "",
    ]
    if extracted is None:
        lines.append("Attachment files were not extracted; only metadata is recorded.")
    else:
        lines.append("Attachment files were extracted alongside this report.")
    lines.append("")
    for index, attachment in enumerate(attachments):
        name = attachment.filename or "(unnamed)"
        line = f"- {name} ({attachment.content_type}, {attachment.size_bytes} bytes)"
        if extracted is not None and extracted[index]:
            line += f" — extracted to {extracted[index]}"
        lines.append(line)
    return "\n".join(lines) + "\n"


_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *[f"COM{i}" for i in range(1, 10)],
    *[f"LPT{i}" for i in range(1, 10)],
}


def _plan_attachment_targets(
    attach_dir: Path, attachments: list[AttachmentMeta]
) -> list[tuple[AttachmentMeta, Path]]:
    """One target path per attachment, collision-free within the message.

    ``next_available_path`` only sees files already on disk, but all
    of a message's targets are planned before any of them is written,
    so two attachments with the same name would otherwise plan the
    same path and the second write would overwrite the first. Track
    planned targets too, and bump the numeric suffix past them.
    """
    planned: list[tuple[AttachmentMeta, Path]] = []
    used: set[Path] = set()
    for attachment in attachments:
        target = next_available_path(
            attach_dir / _safe_attachment_name(attachment.filename)
        )
        while target in used:
            match = re.match(r"^(.*)_(\d+)$", target.stem)
            if match:
                stem = f"{match.group(1)}_{int(match.group(2)) + 1}"
            else:
                stem = f"{target.stem}_2"
            target = target.with_name(f"{stem}{target.suffix}")
        used.add(target)
        planned.append((attachment, target))
    return planned


def _safe_attachment_name(filename: str | None) -> str:
    """A filesystem-safe basename for an attachment filename.

    Filenames come from the message, so they can carry directory
    traversal (``../../evil.exe``), absolute paths, or
    Windows-reserved stems. Take the basename, strip illegal
    characters, and prefix reserved stems, so the extracted file
    always lands inside its ``.attachments`` directory.
    """
    if not filename:
        return "(unnamed)"
    cleaned = sanitize_filename(Path(filename).name)
    if Path(cleaned).stem.upper() in _WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"
    return cleaned


@dataclass(frozen=True)
class _MboxCandidate:
    """One .mbox file a path argument can resolve to."""

    display: str
    path: Path | None = None
    zip_path: Path | None = None
    entry: str | None = None


@dataclass
class _ResolvedMbox:
    """A resolved .mbox: a readable file plus its source label.

    ``from_zip`` marks an entry extracted to a temporary directory:
    its file is gone after the command, so it never gets a checkpoint
    and can never be resumed.
    """

    path: Path
    source: str
    from_zip: bool = False


def _fail(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


_PROGRESS_EVERY = 1000
_EXTRACT_CHUNK = 1024 * 1024
_EXTRACT_PROGRESS_EVERY = 256 * 1024 * 1024
_CHECKPOINT_VERSION = 1
# Checkpoints are written as often as progress is reported: one small
# JSON write per 1,000 messages is negligible next to the import.
_CHECKPOINT_EVERY = _PROGRESS_EVERY


def _checkpoint_path(exports_dir: Path, checkpoint_key: str) -> Path:
    """Checkpoint file for one source .mbox, inside the exports dir.

    The key is the resolved absolute path of the loose .mbox, so the
    same file found via different spellings shares one checkpoint.
    Zip entries never get one (their extracted file is temporary).
    """
    digest = hashlib.sha256(checkpoint_key.encode("utf-8")).hexdigest()[:12]
    return Path(exports_dir) / f"import-checkpoint-{digest}.json"


def _write_checkpoint(
    path: Path, source_key: str, size: int, mtime: float, next_index: int
) -> None:
    """Atomically record how far an import got (next message to read)."""
    ensure_directory(path.parent)
    write_text_atomic(
        path,
        json.dumps(
            {
                "version": _CHECKPOINT_VERSION,
                "source": source_key,
                "size": size,
                "mtime": mtime,
                "next_index": next_index,
            }
        ),
    )


def _read_checkpoint(path: Path, source_key: str, size: int, mtime: float) -> int:
    """Next message index to resume from, or 0 when there is no usable
    checkpoint: missing, corrupt, wrong version, or the .mbox changed
    (different source, size, or mtime) since it was written, which
    would make the recorded offsets wrong."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    if data.get("version") != _CHECKPOINT_VERSION:
        return 0
    if (
        data.get("source") != source_key
        or data.get("size") != size
        or data.get("mtime") != mtime
    ):
        return 0
    next_index = data.get("next_index")
    if not isinstance(next_index, int) or next_index < 0:
        return 0
    return next_index


def _format_size(size: int) -> str:
    """Human-readable byte count ("505 bytes", "1.5 KB", "2.0 GB")."""
    value = float(size)
    unit = "bytes"
    for next_unit in ("KB", "MB", "GB", "TB"):
        if value < 1024:
            break
        value /= 1024
        unit = next_unit
    if unit == "bytes":
        return f"{value:.0f} bytes"
    return f"{value:.1f} {unit}"


def _report_scan_progress(scanned: int) -> None:
    typer.echo(f"  ... {scanned:,} messages scanned", err=True)


def _zip_mbox_candidates(zip_path: Path) -> list[_MboxCandidate]:
    """The .mbox entries inside *zip_path*, as candidates."""
    with zipfile.ZipFile(zip_path) as zf:
        return [
            _MboxCandidate(
                display=f"{zip_path}!{info.filename}",
                zip_path=zip_path,
                entry=info.filename,
            )
            for info in zf.infolist()
            if not info.is_dir() and info.filename.lower().endswith(".mbox")
        ]


def _collect_mbox_candidates(path: Path) -> list[_MboxCandidate]:
    """Collect every .mbox *path* can mean, sorted by display string.

    A bare .mbox file is itself the one candidate. A directory is
    scanned recursively for .mbox files and for .zip files holding
    .mbox entries (an unreadable zip found in a scan is skipped). A
    .zip is read for its .mbox entries.
    """
    if path.is_file():
        if path.suffix.lower() == ".mbox":
            return [_MboxCandidate(display=str(path), path=path)]
        if path.suffix.lower() == ".zip":
            try:
                return _zip_mbox_candidates(path)
            except (zipfile.BadZipFile, OSError):
                _fail(f"{path} is not a readable .zip file.")
        _fail(f"{path} is not an .mbox file, a directory, or a .zip file.")
    if path.is_dir():
        try:
            files = sorted(path.rglob("*"))
        except OSError as exc:
            _fail(f"cannot list {path}: {exc}")
        candidates: list[_MboxCandidate] = []
        for item in files:
            if not item.is_file():
                continue
            if item.suffix.lower() == ".mbox":
                candidates.append(_MboxCandidate(display=str(item), path=item))
            elif item.suffix.lower() == ".zip":
                try:
                    candidates.extend(_zip_mbox_candidates(item))
                except (zipfile.BadZipFile, OSError):
                    continue
        return sorted(candidates, key=lambda c: c.display)
    _fail(f"{path} does not exist.")


def _stdin_is_tty() -> bool:
    return sys.stdin.isatty()


def _choose_mbox_candidate(
    candidates: list[_MboxCandidate], path: Path
) -> _MboxCandidate:
    """Pick one candidate: the only one, or ask when there are several.

    With several and no terminal on stdin, fail listing the candidates
    instead of hanging on a prompt a script cannot answer.
    """
    if not candidates:
        _fail(
            f"no .mbox file found in {path} "
            "(looked for *.mbox files and .mbox entries in *.zip files)."
        )
    if len(candidates) == 1:
        return candidates[0]
    if not _stdin_is_tty():
        lines = [
            f"{path} matches {len(candidates)} .mbox files; "
            "pass one of them explicitly:"
        ]
        lines.extend(f"  {i}. {c.display}" for i, c in enumerate(candidates, 1))
        typer.echo("\n".join(lines), err=True)
        raise typer.Exit(code=1)
    typer.echo(f"{path} matches {len(candidates)} .mbox files:")
    for i, candidate in enumerate(candidates, 1):
        typer.echo(f"  {i}. {candidate.display}")
    while True:
        raw = typer.prompt("Choose a file (number)")
        try:
            choice = int(raw)
        except ValueError:
            choice = 0
        if 1 <= choice <= len(candidates):
            return candidates[choice - 1]
        typer.echo(f"Enter a number from 1 to {len(candidates)}.", err=True)


@contextlib.contextmanager
def _resolve_mbox_path(path: Path) -> Iterator[_ResolvedMbox]:
    """Resolve a CLI path argument to one readable .mbox file.

    A bare .mbox file is used as-is. A directory or .zip resolves to
    its (single, or chosen) .mbox; a .mbox inside a zip is extracted
    to a temporary directory that lives for the command. The yielded
    *source* is the label recorded in reports and journals: the path
    as given, or ``zip!entry`` for an entry (never the temp path).
    """
    candidate = _choose_mbox_candidate(_collect_mbox_candidates(path), path)
    if candidate.path is not None:
        yield _ResolvedMbox(path=candidate.path, source=candidate.display)
        return
    assert candidate.zip_path is not None and candidate.entry is not None
    with zipfile.ZipFile(candidate.zip_path) as zf:
        info = zf.getinfo(candidate.entry)
        typer.echo(
            f"Extracting {candidate.entry} from {candidate.zip_path} "
            f"({_format_size(info.file_size)})...",
            err=True,
        )
        with tempfile.TemporaryDirectory(prefix="gmail-toolkit-mbox-") as tmp:
            dest = Path(tmp) / Path(candidate.entry).name
            copied = 0
            next_report = _EXTRACT_PROGRESS_EVERY
            with zf.open(candidate.entry) as src, dest.open("wb") as dst:
                while True:
                    chunk = src.read(_EXTRACT_CHUNK)
                    if not chunk:
                        break
                    dst.write(chunk)
                    copied += len(chunk)
                    if copied >= next_report:
                        typer.echo(f"  ... {_format_size(copied)} extracted", err=True)
                        next_report += _EXTRACT_PROGRESS_EVERY
            yield _ResolvedMbox(path=dest, source=candidate.display, from_zip=True)


def import_mbox(
    mbox_path: Path,
    exports_dir: Path = Path("exports"),
    brands_path: Path | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    quiet: bool = False,
    log_path: Path | None = None,
    extract_attachments: bool = False,
    save_eml: bool = False,
    source_label: str | None = None,
    progress: Callable[[int], None] | None = None,
    resume: bool = False,
    checkpoint_key: str | None = None,
) -> dict[str, int]:
    """Import *mbox_path*; return counts of total/imported/duplicates/errors.

    With ``dry_run`` set, the same parse/dedupe/filename logic runs but
    nothing is written: no report files, no directories, and no
    extracted attachments, and ``imported`` counts messages that
    *would* be imported. With ``quiet`` set, the per-message lines
    are suppressed; warnings and the final summary still print. With
    ``log_path`` set, one JSON record per message outcome plus a
    summary record is appended to that file, so errors and skips
    survive the terminal. With ``extract_attachments`` set, each
    newly imported message's attachments are written beside its
    report in a ``<stem>.attachments`` directory (never by default:
    attachments can carry malware, and a large Takeout can hold
    gigabytes of them). Extraction happens only for newly imported
    messages, not for duplicates skipped by dedupe. With ``save_eml``
    set, each newly imported message's raw bytes are written beside
    its report as ``<stem>.eml`` (never by default: it duplicates the
    .mbox on disk, roughly 1x its size), with the filename and SHA-256
    recorded in frontmatter and in the journal.

    A checkpoint (``import-checkpoint-<hash>.json`` in the exports
    dir) is written every 1,000 messages during every real import, so
    an interrupted run can be continued with ``resume``: messages
    already processed are skipped without being re-fetched or
    re-parsed (the boundary scan still runs — every import pays it).
    The checkpoint is deleted when a run reads the whole file. Resume
    assumes the exports dir is untouched since the interrupted run:
    a report deleted meanwhile is past the checkpoint and is NOT
    re-created; re-run without ``--resume`` to rebuild it. A
    checkpoint is only trusted when the .mbox is unchanged (same
    source, size, and mtime); otherwise the run starts from the
    beginning. Dry runs never write checkpoints.
    """
    _warn_missing_brands(brands_path)
    source = source_label if source_label is not None else str(mbox_path)
    counts = {
        "total": 0,
        "imported": 0,
        "duplicates": 0,
        "errors": 0,
        "resumed": 0,
        "attachments": 0,
        "attachment_bytes": 0,
        "eml_files": 0,
        "eml_bytes": 0,
    }
    tracker = _DedupeTracker(exports_dir)
    # Checkpointing needs the file's identity (size + mtime) to trust
    # a recorded offset; without it, or for a dry run, no checkpoint
    # is written and resume has nothing to read.
    checkpoint_path: Path | None = None
    checkpoint_size: int | None = None
    checkpoint_mtime: float | None = None
    resumed_from = 0
    checkpoint_warned = False
    if checkpoint_key is not None and not dry_run:
        try:
            stat = mbox_path.stat()
        except OSError:
            stat = None
        if stat is not None:
            checkpoint_path = _checkpoint_path(exports_dir, checkpoint_key)
            checkpoint_size = stat.st_size
            checkpoint_mtime = stat.st_mtime
            if resume:
                if checkpoint_path.exists():
                    resumed_from = _read_checkpoint(
                        checkpoint_path,
                        checkpoint_key,
                        checkpoint_size,
                        checkpoint_mtime,
                    )
                    if resumed_from:
                        typer.echo(
                            f"Resuming from checkpoint: skipping "
                            f"{resumed_from} message(s) already processed.",
                            err=True,
                        )
                    else:
                        typer.echo(
                            "Checkpoint found but unusable (the .mbox "
                            "changed or the checkpoint is corrupt); "
                            "starting from the beginning.",
                            err=True,
                        )
                else:
                    typer.echo(
                        "No checkpoint found; starting from the beginning.",
                        err=True,
                    )
                counts["resumed"] = resumed_from

    def _save_checkpoint(next_index: int) -> None:
        """Best-effort checkpoint write; a failure warns once and the
        import carries on (the worst case is a full re-read later)."""
        nonlocal checkpoint_warned
        if (
            checkpoint_path is None
            or checkpoint_key is None
            or checkpoint_size is None
            or checkpoint_mtime is None
        ):
            return
        try:
            _write_checkpoint(
                checkpoint_path,
                checkpoint_key,
                checkpoint_size,
                checkpoint_mtime,
                next_index,
            )
        except OSError as exc:
            if not checkpoint_warned:
                checkpoint_warned = True
                typer.echo(
                    f"Warning: could not write checkpoint: {exc}; "
                    "resume will not be available for this run.",
                    err=True,
                )

    log_handle = None
    if log_path is not None:
        ensure_directory(Path(log_path).parent)
        log_handle = Path(log_path).open("a", encoding="utf-8")  # noqa: SIM115 - closed in finally below
    completed = False
    messages = iter_mbox(mbox_path, start_index=resumed_from)
    try:
        for index, msg in enumerate(messages, start=resumed_from):
            if limit is not None and counts["total"] >= limit:
                break
            counts["total"] += 1
            if progress is not None and counts["total"] % _PROGRESS_EVERY == 0:
                # Global message number, so a resumed run's progress
                # continues the count instead of restarting it.
                progress(resumed_from + counts["total"])
            record_id: str | None = None
            written: list[Path] = []
            attach_dir: Path | None = None
            eml_record: dict[str, object] = {
                "path": None,
                "sha256": None,
                "saved": False,
            }
            try:
                parsed = parse_message(msg)
                message_id = parsed.message_id or _fallback_id(parsed)
                record_id = message_id
                brand = resolve_brand(parsed.sender, brands_path)
                sender_email = parsed.sender_address or parsed.sender
                # Dry-run must not create directories as a side effect,
                # so compute the would-be path instead of ensuring it.
                sender_dir = (
                    sender_directory_path(exports_dir, brand, sender_email)
                    if dry_run
                    else get_sender_directory(exports_dir, brand, sender_email)
                )
                if tracker.is_duplicate(message_id, sender_dir):
                    counts["duplicates"] += 1
                    outcome = "duplicate"
                    report_name: str | None = None
                    journal_attachments = [
                        {
                            "filename": a.filename,
                            "content_type": a.content_type,
                            "size_bytes": a.size_bytes,
                            "path": None,
                            "extracted": False,
                            "sha256": sha256_hex(a.data),
                        }
                        for a in parsed.attachments
                    ]
                else:
                    email_data = _to_email_data(parsed, message_id)
                    stem = get_base_filename(email_data["date"], email_data["subject"])
                    md_path = next_available_path(sender_dir / f"{stem}.md")
                    attach_dir = sender_dir / f"{stem}.attachments"
                    raw_bytes: bytes | None = None
                    raw_sha: str | None = None
                    eml_path: Path | None = None
                    if save_eml:
                        # The .eml is the message re-serialized from the
                        # parsed mailbox object (no mbox "From " separator
                        # line); the recorded hash is of the bytes
                        # actually written. Write the evidence before the
                        # report that references it; the failure path
                        # below removes it if the report then fails, so
                        # a message ends up with both or neither.
                        raw_bytes = msg.as_bytes()
                        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
                        eml_path = sender_dir / f"{md_path.stem}.eml"
                        eml_record = {
                            "path": str(eml_path),
                            "sha256": raw_sha,
                            "saved": False,
                        }
                        if not dry_run:
                            write_bytes_atomic(eml_path, raw_bytes)
                            written.append(eml_path)
                            counts["eml_files"] += 1
                            counts["eml_bytes"] += len(raw_bytes)
                            eml_record["saved"] = True
                    # Plan extraction targets first: frontmatter and
                    # the journal need the paths whether or not bytes
                    # are written, and the report needs them before it
                    # is generated.
                    planned = _plan_attachment_targets(attach_dir, parsed.attachments)
                    extracted = extract_attachments and not dry_run
                    if extracted and planned:
                        ensure_directory(attach_dir)
                        for attachment, target in planned:
                            write_bytes_atomic(target, attachment.data)
                            written.append(target)
                            counts["attachments"] += 1
                            counts["attachment_bytes"] += attachment.size_bytes
                    journal_attachments = [
                        {
                            "filename": attachment.filename,
                            "content_type": attachment.content_type,
                            "size_bytes": attachment.size_bytes,
                            "path": str(target) if extract_attachments else None,
                            "extracted": bool(extracted),
                            "sha256": sha256_hex(attachment.data),
                        }
                        for attachment, target in planned
                    ]
                    indicators = extract_indicators(parsed)
                    extras: dict[str, object] = {
                        "SourceFile": source,
                        "Attachments": [
                            f"{a.filename or '(unnamed)'} "
                            f"({a.content_type}, {a.size_bytes} bytes)"
                            for a in parsed.attachments
                        ],
                        "AttachmentPaths": (
                            [
                                f"{attach_dir.name}/{target.name}"
                                for _, target in planned
                            ]
                            if extract_attachments
                            else []
                        ),
                        "Urls": indicators.urls,
                        "Domains": indicators.domains,
                        "IPs": indicators.ips,
                        "AttachmentSha256": indicators.attachment_sha256,
                    }
                    if save_eml and eml_path is not None and raw_sha is not None:
                        extras["RawFile"] = eml_path.name
                        extras["RawSha256"] = raw_sha
                    report = generate_forensic_markdown(
                        email_data,
                        brand,
                        extra_frontmatter=extras,
                    )
                    if parsed.attachments:
                        report += _attachments_section(
                            parsed.attachments,
                            extracted=(
                                [
                                    f"{attach_dir.name}/{target.name}"
                                    for _, target in planned
                                ]
                                if extracted
                                else None
                            ),
                        )
                    if not dry_run:
                        write_text_atomic(md_path, report)
                    counts["imported"] += 1
                    outcome = "imported"
                    report_name = str(md_path)
                    if not quiet:
                        verb = "Would import" if dry_run else "Imported"
                        typer.echo(f"  {verb}: {md_path.name}")
                if log_handle is not None:
                    log_handle.write(
                        json.dumps(
                            {
                                "event": "message",
                                "index": index,
                                "message_id": message_id,
                                "subject": parsed.subject,
                                "sender": parsed.sender,
                                "date": (
                                    parsed.date.isoformat()
                                    if parsed.date is not None
                                    else None
                                ),
                                "outcome": outcome,
                                "report": report_name,
                                "body_sha256": _body_hash(parsed),
                                "attachments": journal_attachments,
                                "eml": eml_record,
                                "error": None,
                            }
                        )
                        + "\n"
                    )
            except Exception as exc:  # noqa: BLE001 - resilience is the contract
                # A failed message must not leave orphaned files: drop
                # any attachments written before the failure, and the
                # directory if it is left empty.
                for target in written:
                    target.unlink(missing_ok=True)
                if attach_dir is not None and attach_dir.is_dir():
                    with contextlib.suppress(OSError):
                        attach_dir.rmdir()
                # The .eml above was unlinked with the rest, so the
                # error record must not claim it was saved.
                eml_record = {"path": None, "sha256": None, "saved": False}
                counts["errors"] += 1
                typer.echo(f"Warning: skipping message {index}: {exc}; continuing.")
                if log_handle is not None:
                    log_handle.write(
                        json.dumps(
                            {
                                "event": "message",
                                "index": index,
                                "message_id": record_id,
                                "subject": None,
                                "sender": None,
                                "date": None,
                                "outcome": "error",
                                "report": None,
                                "body_sha256": None,
                                "attachments": [],
                                "eml": eml_record,
                                "error": str(exc),
                            }
                        )
                        + "\n"
                    )
            # Both outcomes count as processed: the message was read and
            # its outcome decided, so a resume may skip past it. (An
            # errored message is retried only by a full re-run; verify
            # lists it as missing.)
            if checkpoint_path is not None and counts["total"] % _CHECKPOINT_EVERY == 0:
                _save_checkpoint(resumed_from + counts["total"])
        else:
            # The iterator was exhausted without a limit break: every
            # message was processed, so there is nothing to resume.
            completed = True
    finally:
        messages.close()
        if log_handle is not None:
            log_handle.write(
                json.dumps(
                    {
                        "event": "summary",
                        "source": source,
                        "dry_run": dry_run,
                        **counts,
                    }
                )
                + "\n"
            )
            log_handle.close()
        if checkpoint_path is not None:
            if completed:
                # Nothing left to resume.
                checkpoint_path.unlink(missing_ok=True)
            elif counts["total"] > 0:
                # Interrupted, limited, or failed mid-run: record the
                # exact position so the next --resume continues here.
                _save_checkpoint(resumed_from + counts["total"])
    return counts


@dataclass
class _MessageSummary:
    """The per-message facts preview needs, from either scan mode.

    ``checkable`` is False only for a shallow-scanned message without a
    Message-ID: its fallback id needs body text, which the shallow scan
    never reads, so it cannot be checked against the exports.
    """

    message_id: str | None
    has_message_id: bool
    sender: str
    sender_address: str
    date: datetime | None
    labels: list[str]
    attachment_files: int
    attachment_bytes: int
    eml_bytes: int
    checkable: bool


def _shallow_attachment_size(part: Message) -> int:
    """Decoded size of an attachment part without decoding it.

    Base64 (what Gmail uses for attachments) is sized arithmetically:
    4 encoded chars carry 3 bytes, minus padding. Any other transfer
    encoding is rare enough to decode just that part.
    """
    cte = (part.get("Content-Transfer-Encoding", "") or "").lower().strip()
    if cte == "base64":
        payload = part.get_payload()
        if not isinstance(payload, str):
            return 0
        cleaned = "".join(payload.split())
        return len(cleaned) * 3 // 4 - cleaned.count("=")
    return len(decode_payload(part))


def _summarize_shallow(msg: Message) -> _MessageSummary:
    """Header-only summary: no body decode, no attachment decode, no
    re-serialisation. Everything preview reports except the raw-size
    total and fallback-id dedupe is derivable from headers plus the
    MIME structure."""
    message_id = decode_header_value(msg.get("Message-ID", "")).strip() or None
    sender = _format_addresses(msg.get("From"))
    date_header = msg.get("Date", "") or ""
    date = parse_date_header(date_header)
    labels = parse_gmail_labels(decode_header_value(msg.get("X-Gmail-Labels", "")))
    attach_files = 0
    attach_bytes = 0
    leaves = list(msg.walk()) if msg.is_multipart() else [msg]
    for part in leaves:
        if part.is_multipart():
            continue
        disposition = (part.get_content_disposition() or "").lower()
        if disposition == "attachment" or part.get_filename():
            attach_files += 1
            attach_bytes += _shallow_attachment_size(part)
    return _MessageSummary(
        message_id=message_id,
        has_message_id=message_id is not None,
        sender=sender,
        sender_address=_first_address(msg.get("From")),
        date=date,
        labels=labels,
        attachment_files=attach_files,
        attachment_bytes=attach_bytes,
        eml_bytes=0,
        checkable=message_id is not None,
    )


def _summarize_full(msg: Message) -> _MessageSummary:
    """Exact summary: full parse plus re-serialisation for the raw size."""
    parsed = parse_message(msg)
    raw_len = len(msg.as_bytes())
    message_id = parsed.message_id or _fallback_id(parsed)
    return _MessageSummary(
        message_id=message_id,
        has_message_id=parsed.message_id is not None,
        sender=parsed.sender,
        sender_address=parsed.sender_address,
        date=parsed.date,
        labels=list(parsed.headers.get("labelids", []) or []),
        attachment_files=len(parsed.attachments),
        attachment_bytes=sum(a.size_bytes for a in parsed.attachments),
        eml_bytes=raw_len,
        checkable=True,
    )


def preview_mbox(
    mbox_path: Path,
    exports_dir: Path = Path("exports"),
    brands_path: Path | None = None,
    limit: int | None = None,
    progress: Callable[[int], None] | None = None,
    full: bool = False,
) -> dict[str, object]:
    """Read-only scan of *mbox_path*; nothing is written.

    Shallow by default: only headers and the MIME structure are read,
    so a large Takeout is scoped in seconds instead of minutes. The
    raw-size total is then estimated from the .mbox file size, and
    messages without a Message-ID are not checked against the exports
    (their fallback ids need body text). Pass ``full=True`` for the
    exact scan: every message fully parsed, exact raw sizes, fallback
    ids for all.
    """
    _warn_missing_brands(brands_path)
    brands = load_brands(brands_path)
    sender_counts: Counter[str] = Counter()
    brand_counts: Counter[str] = Counter()
    label_counts: Counter[str] = Counter()
    date_min: datetime | None = None
    date_max: datetime | None = None
    counts = {
        "total": 0,
        "errors": 0,
        "with_message_id": 0,
        "without_message_id": 0,
        "with_date": 0,
        "without_date": 0,
        "new": 0,
        "duplicates": 0,
        "unchecked": 0,
        "with_attachments": 0,
        "attachment_files": 0,
        "attachment_bytes": 0,
        "eml_files": 0,
        "eml_bytes": 0,
    }
    tracker = _DedupeTracker(exports_dir)
    messages = iter_mbox(mbox_path)
    try:
        for index, msg in enumerate(messages):
            if limit is not None and counts["total"] >= limit:
                break
            counts["total"] += 1
            if progress is not None and counts["total"] % _PROGRESS_EVERY == 0:
                progress(counts["total"])
            try:
                summary = _summarize_full(msg) if full else _summarize_shallow(msg)
            except Exception as exc:  # noqa: BLE001 - resilience is the contract
                counts["errors"] += 1
                typer.echo(f"Warning: skipping message {index}: {exc}; continuing.")
                continue
            if summary.has_message_id:
                counts["with_message_id"] += 1
            else:
                counts["without_message_id"] += 1
            counts["eml_files"] += 1
            counts["eml_bytes"] += summary.eml_bytes
            if summary.date is not None:
                counts["with_date"] += 1
                # Headers mix offsets (and sometimes omit one); compare
                # in UTC so a naive and an aware date never collide.
                utc_date = summary.date
                if utc_date.tzinfo is None:
                    utc_date = utc_date.replace(tzinfo=timezone.utc)
                else:
                    utc_date = utc_date.astimezone(timezone.utc)
                if date_min is None or utc_date < date_min:
                    date_min = utc_date
                if date_max is None or utc_date > date_max:
                    date_max = utc_date
            else:
                counts["without_date"] += 1
            sender_counts[summary.sender or "Unknown Sender"] += 1
            brand = resolve_brand_from_map(summary.sender, brands)
            brand_counts[brand] += 1
            for label in summary.labels:
                label_counts[str(label)] += 1
            if summary.attachment_files:
                counts["with_attachments"] += 1
                counts["attachment_files"] += summary.attachment_files
                counts["attachment_bytes"] += summary.attachment_bytes
            sender_dir = sender_directory_path(
                exports_dir, brand, summary.sender_address or summary.sender
            )
            message_id = summary.message_id
            if summary.checkable and message_id is not None:
                if tracker.is_duplicate(message_id, sender_dir):
                    counts["duplicates"] += 1
                else:
                    counts["new"] += 1
            else:
                counts["unchecked"] += 1
    finally:
        messages.close()
    eml_bytes_estimated = False
    if not full:
        # The shallow scan never re-serialises messages, so the raw
        # total is estimated from the file itself: it runs a fraction
        # of a percent high (the "From " separators are not message
        # bytes) and, with --limit, covers the whole file rather than
        # just the scanned messages.
        counts["eml_bytes"] = mbox_path.stat().st_size
        eml_bytes_estimated = True
    return {
        **counts,
        "date_min": date_min,
        "date_max": date_max,
        "sender_count": len(sender_counts),
        "top_senders": sender_counts.most_common(10),
        "by_brand": brand_counts.most_common(),
        "by_label": label_counts.most_common(),
        "eml_bytes_estimated": eml_bytes_estimated,
        "shallow": not full,
    }


def verify_mbox(
    mbox_path: Path,
    exports_dir: Path = Path("exports"),
    brands_path: Path | None = None,
    limit: int | None = None,
    progress: Callable[[int], None] | None = None,
) -> dict[str, object]:
    """Reconcile *mbox_path* against the reports in *exports_dir*.

    Writes nothing. Every message in the file is classified: present
    in the exports (``verified``), an in-file repeat (``duplicates``),
    or absent from the exports (``missing``, with details). Messages
    sharing an id but with different bodies are reported as
    ``collisions`` — the case plain dedupe cannot see, including two
    distinct no-ID messages that collided on one fallback id.
    Body hashes are truncated to 64 bits in memory: plenty to tell
    bodies apart, without holding a full hash per message for a huge
    file. For a verified message whose report carries ``RawFile``,
    the ``.eml`` beside the report is checked too: it must exist, and
    its SHA-256 must match the frontmatter ``RawSha256``; failures
    are reported as ``eml_problems``. Brand resolution uses the
    current brands settings, so run verify with the same ``--brands``
    the import used.
    """
    _warn_missing_brands(brands_path)
    counts = {
        "total": 0,
        "errors": 0,
        "verified": 0,
        "duplicates": 0,
        "missing": 0,
        "collisions": 0,
        "eml_problems": 0,
    }
    missing_details: list[dict[str, object]] = []
    collision_details: list[dict[str, object]] = []
    error_details: list[dict[str, object]] = []
    eml_details: list[dict[str, object]] = []
    tracker = _DedupeTracker(exports_dir)
    body_hashes: dict[str, tuple[str, int]] = {}
    messages = iter_mbox(mbox_path)
    try:
        for index, msg in enumerate(messages):
            if limit is not None and counts["total"] >= limit:
                break
            counts["total"] += 1
            if progress is not None and counts["total"] % _PROGRESS_EVERY == 0:
                progress(counts["total"])
            try:
                parsed = parse_message(msg)
            except Exception as exc:  # noqa: BLE001 - resilience is the contract
                counts["errors"] += 1
                error_details.append({"index": index, "error": str(exc)})
                continue
            message_id = parsed.message_id or _fallback_id(parsed)
            short_hash = _body_hash(parsed)[:16]
            previous = body_hashes.get(message_id)
            if previous is not None and previous[0] != short_hash:
                counts["collisions"] += 1
                collision_details.append(
                    {
                        "message_id": message_id,
                        "kind": (
                            "fallback" if parsed.message_id is None else "message-id"
                        ),
                        "first_index": previous[1],
                        "index": index,
                        "sender": parsed.sender,
                        "subject": parsed.subject,
                    }
                )
            else:
                body_hashes.setdefault(message_id, (short_hash, index))
            brand = resolve_brand(parsed.sender, brands_path)
            sender_dir = sender_directory_path(
                exports_dir, brand, parsed.sender_address or parsed.sender
            )
            status = tracker.status(message_id, sender_dir)
            if status == "seen":
                counts["duplicates"] += 1
            elif status == "imported":
                counts["verified"] += 1
                report = tracker.report_path(message_id, sender_dir)
                if report is not None:
                    frontmatter = read_report_frontmatter(report)
                    raw_file = frontmatter.get("RawFile")
                    if isinstance(raw_file, str) and raw_file:
                        eml_path = report.parent / raw_file
                        expected = frontmatter.get("RawSha256")
                        if not eml_path.is_file():
                            issue = "missing .eml file"
                        elif (
                            isinstance(expected, str)
                            and expected
                            and _sha256_file(eml_path) != expected
                        ):
                            issue = "hash mismatch"
                        else:
                            issue = ""
                        if issue:
                            counts["eml_problems"] += 1
                            eml_details.append(
                                {
                                    "message_id": message_id,
                                    "sender": parsed.sender,
                                    "subject": parsed.subject,
                                    "issue": issue,
                                    "report": str(report),
                                    "index": index,
                                }
                            )
            else:
                counts["missing"] += 1
                missing_details.append(
                    {
                        "message_id": message_id,
                        "sender": parsed.sender,
                        "subject": parsed.subject,
                        "date": (
                            parsed.date.isoformat() if parsed.date is not None else None
                        ),
                        "index": index,
                    }
                )
    finally:
        messages.close()
    return {
        **counts,
        "missing_details": missing_details,
        "collision_details": collision_details,
        "error_details": error_details,
        "eml_details": eml_details,
    }


@app.command(name="import")
def import_command(
    mbox_path: Path = typer.Argument(
        ...,
        exists=True,
        help="Path to an .mbox file, a directory holding .mbox files, "
        "or a Takeout .zip.",
    ),
    limit: int | None = typer.Option(
        None,
        "--limit",
        callback=positive_int_callback,
        help="Maximum messages to read from the file.",
    ),
    brands_path: Path | None = typer.Option(
        None, "--brands", help="Brands JSON file (defaults to built-in brands)."
    ),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show what would be imported without writing anything.",
    ),
    quiet: bool = typer.Option(
        False, "--quiet", help="Print only the summary, not one line per message."
    ),
    log_path: Path | None = typer.Option(
        None,
        "--log",
        help="Append one JSON record per message outcome, plus a summary, to PATH.",
    ),
    extract_attachments: bool = typer.Option(
        False,
        "--extract-attachments",
        help="Extract attachment bytes beside each new report (off by default).",
    ),
    save_eml: bool = typer.Option(
        False,
        "--save-eml",
        help="Save each new message's raw bytes as <stem>.eml beside its report.",
    ),
    resume: bool = typer.Option(
        False,
        "--resume",
        help="Continue an interrupted import from its checkpoint, "
        "skipping messages already processed. The checkpoint is "
        "written during every import; without this flag a run restarts "
        "from the beginning.",
    ),
    parallel: int | None = typer.Option(
        None,
        "--parallel",
        help="Split the .mbox into N chunks and import them in N "
        "parallel processes, then merge the reports. Needs a single "
        "loose .mbox file (not a directory or a Takeout .zip).",
    ),
) -> None:
    """Import a Takeout .mbox file as forensic Markdown reports.

    Offline: no Gmail API call, no OAuth. Duplicates are skipped, a
    malformed message is counted and skipped, and attachment bytes are
    extracted only with ``--extract-attachments`` (otherwise only
    metadata is recorded in the report). Raw message bytes are saved
    only with ``--save-eml`` (otherwise only the report is written).
    The path may also be a directory (scanned recursively for .mbox
    files and Takeout .zips) or a Takeout .zip; with several matches
    you choose one at a prompt when stdin is a terminal, and the
    command fails listing the matches otherwise.

    An interrupted import leaves a checkpoint (``import-checkpoint-
    <hash>.json`` in the exports dir) recording how far it got;
    ``--resume`` continues from it instead of re-reading the whole
    file. Resume assumes the exports dir is untouched since the
    interrupted run and the .mbox is unchanged; a report deleted
    meanwhile is not re-created (re-run without ``--resume`` to
    rebuild it). Imports from a Takeout .zip cannot be resumed:
    extract the .mbox first.

    ``--parallel N`` splits one large .mbox into N chunks at message
    boundaries and imports them in N processes, then merges the
    reports into the exports dir — the largest available speedup for
    a CPU-bound import (measured 1.8x on 4 cores for an HTML-heavy
    import here; the split and merge are sequential, so it is less
    than the worker count). The chunks and per-chunk exports live
    beside the source and the target until the merge; a failed run
    leaves them for a retry with ``--resume``. The combined counts
    are per-chunk sums, and the summary also prints the merged unique
    report count.
    """
    if resume and dry_run:
        raise typer.BadParameter("--resume cannot be combined with --dry-run")
    if resume and limit is not None:
        raise typer.BadParameter("--resume cannot be combined with --limit")
    if parallel is not None:
        if parallel < 2:
            raise typer.BadParameter("--parallel needs at least 2 workers")
        if limit is not None:
            raise typer.BadParameter("--parallel cannot be combined with --limit")
        if dry_run:
            raise typer.BadParameter("--parallel cannot be combined with --dry-run")
        if not mbox_path.is_file() or mbox_path.suffix.lower() != ".mbox":
            raise typer.BadParameter(
                "--parallel needs a single loose .mbox file, not a "
                "directory or a Takeout .zip"
            )
        typer.echo(
            f"Importing {mbox_path} "
            f"({_format_size(mbox_path.stat().st_size)}) in {parallel} "
            "parallel chunks...",
            err=True,
        )
        counts = import_parallel(
            mbox_path,
            exports_dir,
            parts=parallel,
            brands_path=brands_path,
            quiet=quiet,
            log_path=log_path,
            extract_attachments=extract_attachments,
            save_eml=save_eml,
            source_label=str(mbox_path),
            resume=resume,
        )
    else:
        with _resolve_mbox_path(mbox_path) as resolved:
            if resume and resolved.from_zip:
                _fail(
                    "cannot resume an import from a Takeout .zip entry: "
                    "extract the .mbox first, then resume from the loose file"
                )
            typer.echo(
                f"Importing {resolved.source} "
                f"({_format_size(resolved.path.stat().st_size)})...",
                err=True,
            )
            counts = import_mbox(
                resolved.path,
                exports_dir,
                brands_path,
                limit,
                dry_run,
                quiet,
                log_path,
                extract_attachments,
                save_eml,
                source_label=resolved.source,
                progress=None if quiet else _report_scan_progress,
                resume=resume,
                checkpoint_key=None
                if resolved.from_zip
                else str(resolved.path.resolve()),
            )
    verb = "would be imported" if dry_run else "imported"
    summary = (
        f"\n{counts['imported']} {verb}, {counts['duplicates']} duplicate(s) "
        f"skipped, {counts['errors']} error(s) skipped, "
        f"{counts['total']} read."
    )
    if counts["resumed"]:
        summary += (
            f" Resumed from checkpoint: {counts['resumed']} message(s) "
            "already processed."
        )
    if extract_attachments:
        summary += (
            f" {counts['attachments']} attachment(s) extracted "
            f"({counts['attachment_bytes']} bytes)."
        )
    if save_eml:
        summary += (
            f" {counts['eml_files']} .eml file(s) saved ({counts['eml_bytes']} bytes)."
        )
    if parallel is not None:
        summary += f" Merged into {exports_dir}: {counts['merged']} unique report(s)."
    typer.echo(summary)


@app.command()
def preview(
    mbox_path: Path = typer.Argument(
        ...,
        exists=True,
        help="Path to an .mbox file, a directory holding .mbox files, "
        "or a Takeout .zip to scan.",
    ),
    limit: int | None = typer.Option(
        None,
        "--limit",
        callback=positive_int_callback,
        help="Maximum messages to scan from the file.",
    ),
    brands_path: Path | None = typer.Option(
        None, "--brands", help="Brands JSON file (defaults to built-in brands)."
    ),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    full: bool = typer.Option(
        False,
        "--full",
        help="Parse every message fully: exact raw sizes and fallback ids "
        "for messages without one. Slower on large Takeouts.",
    ),
) -> None:
    """Scan a Takeout .mbox file without writing anything.

    Reports how many messages the file holds, what date span they
    cover, who the top senders are, and how many would be new versus
    duplicates against the existing exports, so a large Takeout can
    be scoped before running a real import. The scan is shallow by
    default (headers and MIME structure only), so it runs in seconds
    on a large file; raw sizes are estimated from the file size and
    messages without a Message-ID are not checked against the exports.
    Pass ``--full`` for the exact scan. The path may also be a
    directory or a Takeout .zip (see ``import``).
    """
    with _resolve_mbox_path(mbox_path) as resolved:
        typer.echo(
            f"Scanning {resolved.source} "
            f"({_format_size(resolved.path.stat().st_size)})...",
            err=True,
        )
        data = preview_mbox(
            resolved.path,
            exports_dir,
            brands_path,
            limit,
            progress=_report_scan_progress,
            full=full,
        )
        source = resolved.source
    date_min = data["date_min"]
    date_max = data["date_max"]
    if isinstance(date_min, datetime) and isinstance(date_max, datetime):
        date_span = f"{date_min.isoformat()} to {date_max.isoformat()}"
    else:
        date_span = "unknown (no parseable dates)"
    typer.echo(f"Preview: {source}")
    typer.echo(f"Messages: {data['total']} ({data['errors']} error(s) skipped)")
    typer.echo(f"Date span: {date_span} ({data['without_date']} without a date)")
    if data["shallow"]:
        typer.echo(
            f"Message-ID: {data['with_message_id']} with, "
            f"{data['without_message_id']} without (not dedupe-checked)"
        )
    else:
        typer.echo(
            f"Message-ID: {data['with_message_id']} with, "
            f"{data['without_message_id']} without (fallback ids)"
        )
    typer.echo(
        f"Against {exports_dir}: {data['new']} new, "
        f"{data['duplicates']} duplicate(s) would be skipped"
    )
    if data["unchecked"]:
        typer.echo(
            f"  {data['unchecked']} without Message-ID not checked "
            "against exports (shallow scan)"
        )
    typer.echo(
        f"Messages with attachments: {data['with_attachments']} "
        f"({data['attachment_files']} files, {data['attachment_bytes']} bytes)"
    )
    eml_line = (
        f"Raw messages (.eml): {data['eml_files']} files, {data['eml_bytes']} bytes"
    )
    if data["eml_bytes_estimated"]:
        eml_line += " (estimated from the .mbox file size)"
    typer.echo(eml_line)
    typer.echo(f"Unique senders: {data['sender_count']}")
    typer.echo("By brand:")
    for brand, count in cast(list[tuple[str, int]], data["by_brand"]):
        typer.echo(f"  {brand}: {count}")
    typer.echo("By label:")
    for label, count in cast(list[tuple[str, int]], data["by_label"]):
        typer.echo(f"  {label}: {count}")
    typer.echo("Top senders:")
    for sender, count in cast(list[tuple[str, int]], data["top_senders"]):
        typer.echo(f"  {sender}: {count}")


@app.command()
def verify(
    mbox_path: Path = typer.Argument(
        ...,
        exists=True,
        help="Path to an .mbox file, a directory holding .mbox files, "
        "or a Takeout .zip to reconcile.",
    ),
    limit: int | None = typer.Option(
        None,
        "--limit",
        callback=positive_int_callback,
        help="Maximum messages to check from the file.",
    ),
    brands_path: Path | None = typer.Option(
        None, "--brands", help="Brands JSON file (defaults to built-in brands)."
    ),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
) -> None:
    """Reconcile a Takeout .mbox file against the exports, writing nothing.

    Reports how many messages in the file already have a report, how
    many are in-file duplicates, and — the actionable part — which
    messages have no report, plus any id collisions (same id, different
    body) and unparseable messages. Run it after an import to prove
    the import completed; use the same ``--brands`` the import used.
    The path may also be a directory or a Takeout .zip (see ``import``).
    """
    with _resolve_mbox_path(mbox_path) as resolved:
        typer.echo(
            f"Verifying {resolved.source} "
            f"({_format_size(resolved.path.stat().st_size)})...",
            err=True,
        )
        data = verify_mbox(
            resolved.path,
            exports_dir,
            brands_path,
            limit,
            progress=_report_scan_progress,
        )
        source = resolved.source
    typer.echo(f"Verify: {source}")
    typer.echo(f"Messages: {data['total']} ({data['errors']} error(s) unparseable)")
    typer.echo(
        f"Verified present: {data['verified']}, "
        f"in-file duplicates: {data['duplicates']}, "
        f"missing: {data['missing']}, collisions: {data['collisions']}, "
        f".eml problems: {data['eml_problems']}"
    )
    missing = cast(list[dict[str, object]], data["missing_details"])
    if missing:
        typer.echo("Missing reports:")
        for item in missing:
            typer.echo(
                f"  {item['message_id']} — {item['sender']} — "
                f"{str(item['subject'])[:80]}"
            )
    collisions = cast(list[dict[str, object]], data["collision_details"])
    if collisions:
        typer.echo("Collisions (same id, different body):")
        for item in collisions:
            typer.echo(
                f"  {item['message_id']} ({item['kind']}) — first at "
                f"#{item['first_index']}, again at #{item['index']} — "
                f"{item['sender']} — {str(item['subject'])[:80]}"
            )
    errors = cast(list[dict[str, object]], data["error_details"])
    if errors:
        typer.echo("Unparseable messages:")
        for item in errors:
            typer.echo(f"  #{item['index']}: {item['error']}")
    eml_problems = cast(list[dict[str, object]], data["eml_details"])
    if eml_problems:
        typer.echo("Raw .eml problems:")
        for item in eml_problems:
            typer.echo(
                f"  {item['message_id']} ({item['issue']}) — {item['sender']} — "
                f"{str(item['subject'])[:80]}"
            )
