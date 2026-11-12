"""Archive messages from Gmail as forensic Markdown."""

from __future__ import annotations

import hashlib
from email.utils import parseaddr
from pathlib import Path

import typer

from ..auth import get_gmail_service
from ..branding import resolve_brand
from ..gmail_api import batch_get_messages, decode_raw_message, list_message_ids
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


def _warn_missing_brands(brands_path: Path | None) -> None:
    if brands_path is not None and not Path(brands_path).exists():
        # A mistyped --brands path must not silently fall back to the
        # built-in brands: say so, then fall back (load_brands' contract).
        typer.echo(
            f"Warning: brands file not found: {brands_path}; using built-in defaults."
        )


def archive_message_ids(
    service: GmailService,
    message_ids: list[str],
    *,
    brands_path: Path | None = None,
    exports_dir: Path = Path("exports"),
    save_eml: bool = False,
    quiet: bool = False,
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
    """
    if not message_ids:
        if not quiet:
            typer.echo("No messages found.")
        return 0, 0

    # One batch call per chunk of messages, not one get per message.
    full_messages = batch_get_messages(service, message_ids)
    raw_messages = (
        batch_get_messages(service, message_ids, message_format="raw")
        if save_eml
        else [None] * len(full_messages)
    )
    if len(raw_messages) != len(full_messages):
        raise ValueError(
            f"Raw fetch returned {len(raw_messages)} messages for "
            f"{len(full_messages)} archived; refusing to pair them."
        )

    tracker = _DedupeTracker(exports_dir)
    archived = 0
    skipped = 0
    for raw_msg, raw_payload in zip(full_messages, raw_messages, strict=True):
        email_data = parse_gmail_payload(raw_msg)
        message_id = email_data["id"] or ""
        # Bare address for the directory, mirroring the mbox importer
        # (which uses the parsed sender_address, not the From header).
        _name, address = parseaddr(email_data["sender"])
        sender_email = address or email_data["sender"]
        brand = resolve_brand(email_data["sender"], brands_path)
        sender_dir = get_sender_directory(exports_dir, brand, sender_email)
        if tracker.is_duplicate(message_id, sender_dir):
            if not quiet:
                typer.echo(f"  Skipped (already archived): {email_data['subject']}")
            skipped += 1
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
            typer.echo(f"  Archived: {md_path.name}")
        archived += 1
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
) -> None:
    """Archive the newest messages (optionally matching a Gmail search)."""
    _warn_missing_brands(brands_path)
    service = get_gmail_service()
    if query:
        typer.echo(f"Archiving the newest {limit} message(s) matching: {query}")
    else:
        typer.echo(f"Archiving the newest {limit} message(s)")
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
    typer.echo(f"{archived} archived.")


if __name__ == "__main__":
    app()
