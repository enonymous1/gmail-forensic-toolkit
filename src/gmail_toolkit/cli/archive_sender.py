"""Archive messages from Gmail as forensic Markdown."""

from __future__ import annotations

import hashlib
import logging
from email.utils import parseaddr
from pathlib import Path

import typer
from googleapiclient.errors import HttpError

from ..auth import get_gmail_service
from ..branding import resolve_brand
from ..gmail_api import (
    _normalize_label_name,
    batch_get_messages,
    decode_raw_message,
    get_or_create_label,
    list_labels,
    list_message_ids,
    modify_messages,
)
from ..paths import (
    get_base_filename,
    get_sender_directory,
    next_available_path,
    write_bytes_atomic,
    write_text_atomic,
)
from ..process_email import (
    generate_forensic_markdown,
    parse_gmail_payload,
    save_source_files,
)
from ..services import GmailService
from .mbox import _DedupeTracker
from .validators import positive_int_callback

app = typer.Typer(help="Archive emails from Gmail.")

logger = logging.getLogger(__name__)


def _warn_missing_brands(brands_path: Path | None) -> None:
    if brands_path is not None and not Path(brands_path).exists():
        # A mistyped --brands path must not silently fall back to the
        # built-in brands: say so, then fall back (load_brands' contract).
        typer.echo(
            f"Warning: brands file not found: {brands_path}; using built-in defaults."
        )


def _label_message(
    service: GmailService,
    gmail_id: str | None,
    brand: str,
    subject: str,
    remove_ids: list[str],
    *,
    quiet: bool,
) -> bool:
    """File one message live under its brand label; True when labelled.

    A labelling failure never loses the archive — the file is already
    written, or was written by an earlier run — it is warned about
    and the run continues.
    """
    try:
        if gmail_id is None:
            raise ValueError("message has no Gmail id to label")
        brand_id = get_or_create_label(service, brand)
        modify_messages(service, [gmail_id], [brand_id], remove_ids)
    except (HttpError, ValueError) as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        logger.warning("Could not label message %r -> %r: %s", subject, brand, exc)
        if not quiet:
            detail = f"HTTP {status}" if status is not None else str(exc)
            typer.echo(f"  Could not label {subject!r}: {detail}")
        return False
    logger.info("Labeled %r -> %r", subject, brand)
    return True


def archive_message_ids(
    service: GmailService,
    message_ids: list[str],
    *,
    brands_path: Path | None = None,
    exports_dir: Path = Path("exports"),
    save_eml: bool = False,
    quiet: bool = False,
    label: bool = False,
    remove_labels: list[str] | None = None,
    force: bool = False,
    slice_size: int = 100,
) -> tuple[int, int]:
    """Archive the given Gmail message ids; return ``(archived, skipped)``.

    A message whose Message-ID is already in its destination sender
    directory (from a Takeout import or an earlier live archive) or
    already seen in this run is skipped, not written twice. The check
    is the mbox importer's dedup tracker, so live and Takeout archives
    dedupe against each other on the same identifier (the RFC
    ``Message-ID`` header, or the shared deterministic fallback for
    messages without one).

    With ``save_eml`` set, each message is also fetched in ``raw``
    format (one extra batched fetch for the run, in the same order)
    and its bytes saved beside its report as ``<stem>.eml``, with the
    filename and SHA-256 recorded in frontmatter. Off by default:
    the raw fetch doubles the messages.get calls for the run.

    With ``label`` set, each newly archived message is also filed
    live under its derived brand label (created when missing, via
    the normalized lookup, so a live "Vendetta Online" matches a
    derived "Vendetta-Online"). ``remove_labels`` names labels to
    strip in the same call; it needs ``label``. A labelling failure
    never loses the archive — the file is already written, or was written
    by an earlier run — it is warned about and the run continues.
    Labelling runs for already-archived messages too: a skip only
    skips the file write, not the filing, so mail that arrived
    after the relabel still gets filed and taken out of the inbox
    instead of being left exactly as it arrived.

    With ``force`` set, the dedup check is skipped entirely and the
    message is written even when its id is already in the archive
    (the filename is suffixed on collision, so nothing is
    overwritten). That is the escape hatch for a wrong skip: the
    dedup is a pure id match — the sender may reuse a Message-ID,
    or two header-less messages may share a fallback id — and the
    live path has no body comparison to tell a true duplicate from
    a collision. A skip names the existing report, so the match can
    be checked before forcing.

    Messages are processed in slices of ``slice_size`` (100 by
    default): each slice is fetched, written, and filed before the
    next is fetched, so a fatal fetch error in a later slice leaves
    the earlier slices already archived instead of losing the whole
    run, and progress shows as slices land.
    """
    if not message_ids:
        if not quiet:
            typer.echo("No messages found.")
        return 0, 0

    remove_ids: list[str] = []
    if label and remove_labels:
        live = {
            _normalize_label_name(str(item.get("name", ""))): str(item.get("id", ""))
            for item in list_labels(service)
            if item.get("id")
        }
        for name in remove_labels:
            label_id = live.get(_normalize_label_name(name))
            if label_id is None:
                logger.warning("Skipped remove label: label not found: %r", name)
                if not quiet:
                    typer.echo(f"  Skipped remove label: label not found: {name}")
                continue
            remove_ids.append(label_id)

    tracker = _DedupeTracker(exports_dir)
    archived = 0
    skipped = 0
    labeled = 0
    for start in range(0, len(message_ids), slice_size):
        # Fetch, write, and file one slice at a time instead of
        # fetching the whole run up front: a quota refusal (or any
        # fatal fetch error) in a later slice leaves the earlier
        # slices already archived on disk, and the terminal shows
        # progress as slices land instead of staying silent until
        # the end of a long fetch.
        chunk = message_ids[start : start + slice_size]
        # One batch call per chunk of messages, not one get per message.
        full_messages = batch_get_messages(service, chunk)
        raw_messages = (
            batch_get_messages(service, chunk, message_format="raw")
            if save_eml
            else [None] * len(full_messages)
        )
        if len(raw_messages) != len(full_messages):
            raise ValueError(
                f"Raw fetch returned {len(raw_messages)} messages for "
                f"{len(full_messages)} archived; refusing to pair them."
            )
        for raw_msg, raw_payload in zip(full_messages, raw_messages, strict=True):
            email_data = parse_gmail_payload(raw_msg)
            message_id = email_data["id"] or ""
            # Bare address for the directory, mirroring the mbox importer
            # (which uses the parsed sender_address, not the From header).
            _name, address = parseaddr(email_data["sender"])
            sender_email = address or email_data["sender"]
            brand = resolve_brand(email_data["sender"], brands_path)
            sender_dir = get_sender_directory(exports_dir, brand, sender_email)
            if not force and tracker.is_duplicate(message_id, sender_dir):
                existing = tracker.report_path(message_id, sender_dir)
                detail = (
                    f" (see {existing})"
                    if existing is not None
                    else " (already seen in this run)"
                )
                if not quiet:
                    typer.echo(
                        f"  Skipped (already archived): {email_data['subject']}{detail}"
                    )
                logger.info(
                    "Skipped (already archived): %s%s", email_data["subject"], detail
                )
                skipped += 1
                if label and _label_message(
                    service,
                    raw_msg.get("id"),
                    brand,
                    email_data["subject"],
                    remove_ids,
                    quiet=quiet,
                ):
                    labeled += 1
                continue
            base_name = get_base_filename(email_data["date"], email_data["subject"])

            md_path = next_available_path(sender_dir / f"{base_name}.md")
            extras: dict[str, object] | None = None
            if save_eml:
                if not isinstance(raw_payload, dict) or not raw_payload.get("raw"):
                    raise ValueError(
                        f"Raw payload missing for message {raw_msg.get('id')}; "
                        "refusing to write a report without its .eml."
                    )
                raw_bytes = decode_raw_message(str(raw_payload["raw"]))
                eml_name = f"{md_path.stem}.eml"
                # Write the evidence before the report that references it.
                write_bytes_atomic(sender_dir / eml_name, raw_bytes)
                extras = {
                    "RawFile": eml_name,
                    "RawSha256": hashlib.sha256(raw_bytes).hexdigest(),
                }
            write_text_atomic(
                md_path, generate_forensic_markdown(email_data, brand, extras)
            )
            # Source files share the stem of the Markdown file actually written,
            # so a collision-suffixed report still pairs with its sources.
            save_source_files(email_data, sender_dir, md_path.stem)
            if not quiet:
                suffix = " (+ .eml)" if save_eml else ""
                typer.echo(f"  Archived: {md_path}{suffix}")
            logger.info("Archived %s", md_path)
            archived += 1
            if label and _label_message(
                service,
                raw_msg.get("id"),
                brand,
                email_data["subject"],
                remove_ids,
                quiet=quiet,
            ):
                labeled += 1
    if label and not quiet and labeled:
        typer.echo(f"{labeled} labelled.")
    return archived, skipped


def archive_contact(
    service: GmailService,
    email: str,
    limit: int = 50,
    brands_path: Path | None = None,
    exports_dir: Path = Path("exports"),
    save_eml: bool = False,
) -> int:
    """Archive messages from *email*; return the number archived.

    Messages already archived are skipped, not written twice; the
    skipped count is reported but not returned.
    """
    _warn_missing_brands(brands_path)
    query = f"from:{email}"
    typer.echo(f"Archiving messages from: {email}")

    message_ids = list_message_ids(service, query=query, max_results=limit)
    archived, skipped = archive_message_ids(
        service,
        message_ids,
        brands_path=brands_path,
        exports_dir=exports_dir,
        save_eml=save_eml,
    )
    if skipped:
        typer.echo(f"{skipped} already archived, skipped.")
    return archived


@app.command()
def contact(
    email: str = typer.Argument(..., help="Sender email address to archive."),
    limit: int = typer.Option(
        50,
        "--limit",
        callback=positive_int_callback,
        help="Maximum messages to archive.",
    ),
    brands_path: Path | None = typer.Option(
        None, "--brands", help="Brands JSON file (defaults to built-in brands)."
    ),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    save_eml: bool = typer.Option(
        False,
        "--save-eml",
        help="Fetch each message raw too; save <stem>.eml beside its report.",
    ),
) -> None:
    """Archive all messages from a specific sender."""
    service = get_gmail_service()
    archive_contact(
        service,
        email,
        limit=limit,
        brands_path=brands_path,
        exports_dir=exports_dir,
        save_eml=save_eml,
    )


@app.command()
def recent(
    limit: int = typer.Option(
        1,
        "--limit",
        callback=positive_int_callback,
        help="Maximum messages to archive, newest first.",
    ),
    query: str | None = typer.Option(
        None,
        "--query",
        help="Gmail search query; newest matching messages. Omit for newest overall.",
    ),
    brands_path: Path | None = typer.Option(
        None, "--brands", help="Brands JSON file (defaults to built-in brands)."
    ),
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    save_eml: bool = typer.Option(
        False,
        "--save-eml",
        help="Fetch each message raw too; save <stem>.eml beside its report.",
    ),
    label: bool = typer.Option(
        False,
        "--label",
        help="Also apply the derived brand label to each archived message "
        "(creating the label if it is missing).",
    ),
    remove_labels: str | None = typer.Option(
        None,
        "--remove-labels",
        help="Comma-separated labels to remove when --label is set "
        "(e.g. INBOX). Requires --label.",
    ),
    inbox_only: bool = typer.Option(
        False,
        "--inbox-only",
        help="Only consider messages in the inbox (adds in:inbox to the search).",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Archive even when the message id is already in the local archive "
        "(bypasses the dedup check).",
    ),
) -> None:
    """Archive the newest messages (optionally matching a Gmail search)."""
    remove = tuple(
        name.strip() for name in (remove_labels or "").split(",") if name.strip()
    )
    if remove and not label:
        raise typer.BadParameter("--remove-labels requires --label.")
    _warn_missing_brands(brands_path)
    service = get_gmail_service()
    effective_query = query
    if inbox_only:
        effective_query = f"in:inbox {query}" if query else "in:inbox"
    if query:
        typer.echo(
            f"Archiving the newest {limit} message(s) matching: {effective_query}"
        )
    else:
        typer.echo(f"Archiving the newest {limit} message(s)")
    message_ids = list_message_ids(service, query=effective_query, max_results=limit)
    archived, skipped = archive_message_ids(
        service,
        message_ids,
        brands_path=brands_path,
        exports_dir=exports_dir,
        save_eml=save_eml,
        label=label,
        remove_labels=list(remove),
        force=force,
    )
    if skipped:
        typer.echo(f"{skipped} already archived, skipped.")
    typer.echo(f"{archived} archived.")


if __name__ == "__main__":
    app()
