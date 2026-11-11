"""Gmail Forensic Toolkit CLI entry point."""

from __future__ import annotations

import logging
from pathlib import Path

import typer

from .. import __version__
from . import (
    archive_sender,
    batch_archive,
    brands,
    calendar,
    filters,
    get_digest,
    index,
    labels,
    mbox,
    organize_sender,
    restore_metadata,
    scrape_senders,
    serve,
    tags,
)

app = typer.Typer(help="Gmail Forensic Toolkit CLI")


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"gmail-toolkit {__version__}")
        raise typer.Exit()


@app.callback()
def _callback(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        is_eager=True,
        help="Enable debug logging (retry warnings, conversion fallbacks).",
    ),
    log_file: Path | None = typer.Option(
        None,
        "--log-file",
        is_eager=True,
        help=(
            "Write the log to this file as well as stderr, so a live run "
            "leaves a review record (every Gmail API call, its duration, "
            "and its outcome). The file always gets DEBUG records, even "
            "without --verbose; stderr stays at WARNING unless --verbose."
        ),
    ),
) -> None:
    """Gmail Forensic Toolkit CLI."""
    # Runs before every subcommand (pass it before the subcommand name:
    # ``gmail-toolkit --verbose scrape ...``). Without --verbose only
    # warnings and errors are logged; with it, debug records surface too.
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        force=True,
    )
    if log_file is not None:
        # The file is the durable review record: it always gets DEBUG,
        # even when stderr stays at WARNING (no --verbose). Two guards
        # keep third-party debug noise out of both outputs. First, the
        # stderr handler's level is set explicitly: basicConfig leaves
        # it at NOTSET, so dropping the root level to DEBUG would
        # otherwise flood the terminal with urllib3 connection lines.
        # Second, the file handler hangs off the ``gmail_toolkit``
        # logger, not the root, so the file carries toolkit records
        # only — never library chatter.
        root = logging.getLogger()
        root.setLevel(logging.DEBUG)
        for handler in root.handlers:
            if isinstance(handler, logging.StreamHandler) and not isinstance(
                handler, logging.FileHandler
            ):
                handler.setLevel(logging.DEBUG if verbose else logging.WARNING)
        for noisy in ("urllib3", "googleapiclient", "httplib2"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            logging.Formatter("%(levelname)s %(name)s: %(message)s")
        )
        toolkit_logger = logging.getLogger("gmail_toolkit")
        toolkit_logger.setLevel(logging.DEBUG)
        toolkit_logger.addHandler(file_handler)


app.add_typer(scrape_senders.app, name="scrape")
app.add_typer(archive_sender.app, name="archive")
app.add_typer(organize_sender.app, name="organize")
app.add_typer(batch_archive.app, name="batch")
app.add_typer(get_digest.app, name="digest")
app.add_typer(restore_metadata.app, name="restore")
app.add_typer(labels.app, name="labels")
app.add_typer(filters.app, name="filters")
app.add_typer(brands.app, name="brands")
app.add_typer(calendar.app, name="calendar")
app.add_typer(mbox.app, name="mbox")
app.add_typer(index.app, name="index")
app.add_typer(tags.app, name="tags")

# A top-level command, not a group: serving is a mode switch, and
# "gmail-toolkit serve" reads better than "gmail-toolkit viewer serve".
app.command(name="serve")(serve.serve)


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":
    main()
