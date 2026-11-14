"""Gmail Forensic Toolkit CLI entry point."""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime
from pathlib import Path

import typer

from .. import __version__
from ..gmail_api import QuotaLimiter, set_quota_limiter
from ..settings import DEFAULT_SETTINGS
from . import (
    archive_sender,
    batch_archive,
    brands,
    calendar,
    exports,
    filters,
    get_digest,
    index,
    labels,
    mbox,
    messages,
    organize_sender,
    restore_metadata,
    scrape_senders,
    serve,
    tags,
)

app = typer.Typer(help="Gmail Forensic Toolkit CLI")

# Global options that take a value (the value is the next token).
_GLOBAL_OPTIONS_WITH_VALUE = frozenset({"--log-file"})
# Global flags (no value). Anything else starting with "-" before the
# command words is skipped the same way, defensively.
_GLOBAL_FLAGS = frozenset({"--verbose", "--version", "--help"})


def _command_words(argv: list[str]) -> list[str]:
    """The command path from *argv* (["labels", "cleanup"], ...).

    Global options come first and are skipped (--log-file swallows
    its value too); collection stops at the first option after the
    command words start, so subcommand options never leak into the
    path. An empty list means no subcommand was given.
    """
    words: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in _GLOBAL_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if token.startswith("--log-file="):
            index += 1
            continue
        if token.startswith("-"):
            if words:
                break
            index += 1
            continue
        words.append(token)
        index += 1
    return words


def _auto_log_path(argv: list[str]) -> Path | None:
    """Per-run log file for *argv*, or None when no command was given.

    ``logs/<command>/<timestamp>.log`` in the working directory, so
    one file holds one run, runs never mix, and each command's
    history sits in its own directory. The timestamp is local time,
    seconds included, so two runs in the same minute still get
    different files.
    """
    words = _command_words(argv)
    if not words:
        return None
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    return Path("logs").joinpath(*words) / f"{stamp}.log"


def _auto_log_enabled() -> bool:
    """Whether per-run log files are created; GMAIL_AUTO_LOG opts out."""
    return os.environ.get("GMAIL_AUTO_LOG", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _attach_log_file(path: Path, *, verbose: bool) -> logging.Logger:
    """Attach a DEBUG file handler for toolkit records; return its logger.

    The file always gets DEBUG, even when stderr stays at WARNING
    (no --verbose). Two guards keep third-party debug noise out of
    both outputs. First, the stderr handler's level is set
    explicitly: basicConfig leaves it at NOTSET, so dropping the
    root level to DEBUG would otherwise flood the terminal with
    urllib3 connection lines. Second, the file handler hangs off the
    ``gmail_toolkit`` logger, not the root, so the file carries
    toolkit records only — never library chatter.
    """
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for handler in root.handlers:
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler, logging.FileHandler
        ):
            handler.setLevel(logging.DEBUG if verbose else logging.WARNING)
    for noisy in ("urllib3", "googleapiclient", "httplib2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    toolkit_logger = logging.getLogger("gmail_toolkit")
    toolkit_logger.setLevel(logging.DEBUG)
    toolkit_logger.addHandler(file_handler)
    return toolkit_logger


def _log_run_header(toolkit_logger: logging.Logger) -> None:
    """One header line per run, so an appended file stays attributable."""
    started = datetime.now().isoformat(timespec="seconds")
    toolkit_logger.info(
        "Run started %s | gmail-toolkit %s | version %s",
        started,
        " ".join(sys.argv[1:]),
        __version__,
    )


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"gmail-toolkit {__version__}")
        raise typer.Exit()


def _install_quota_limiter() -> None:
    """Install the process-wide quota limiter (2,400 units/min).

    ``GMAIL_QUOTA_UNITS_PER_MINUTE`` overrides the budget; a bad
    value warns and falls back to the default rather than killing
    the command.
    """
    budget = DEFAULT_SETTINGS.quota_units_per_minute
    raw = os.environ.get("GMAIL_QUOTA_UNITS_PER_MINUTE")
    if raw is not None:
        try:
            budget = int(raw)
        except ValueError:
            typer.echo(
                f"Warning: GMAIL_QUOTA_UNITS_PER_MINUTE={raw!r} is not a "
                f"number; using {budget}/min.",
                err=True,
            )
    set_quota_limiter(QuotaLimiter(budget))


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
            "without --verbose; stderr stays at WARNING unless --verbose. "
            "Without this option each run logs to its own file under "
            "logs/ instead (logs/<command>/<timestamp>.log); set "
            "GMAIL_AUTO_LOG=0 to turn that off."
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
    # Pace Gmail API calls so this process cannot trip the
    # per-minute quota on its own (waits instead of sending).
    _install_quota_limiter()
    if log_file is not None:
        # Explicit path: the durable review record, as before.
        toolkit_logger = _attach_log_file(log_file, verbose=verbose)
        _log_run_header(toolkit_logger)
    elif _auto_log_enabled():
        # No explicit path: one file per run under logs/, so runs
        # never mix in a single appended file. A failure to create
        # it must not kill the command — warn and carry on without
        # file logging. (--version and --help exit before this runs,
        # and a bare invocation has no command words, so neither
        # leaves a file behind.)
        auto_path = _auto_log_path(sys.argv[1:])
        if auto_path is not None:
            try:
                toolkit_logger = _attach_log_file(auto_path, verbose=verbose)
            except OSError:
                typer.echo(
                    f"Warning: could not open log file {auto_path}; "
                    "continuing without file logging.",
                    err=True,
                )
            else:
                _log_run_header(toolkit_logger)
                typer.echo(f"Logging to {auto_path}", err=True)


app.add_typer(scrape_senders.app, name="scrape")
app.add_typer(archive_sender.app, name="archive")
app.add_typer(organize_sender.app, name="organize")
app.add_typer(batch_archive.app, name="batch")
app.add_typer(get_digest.app, name="digest")
app.add_typer(restore_metadata.app, name="restore")
app.add_typer(labels.app, name="labels")
app.add_typer(messages.app, name="messages")
app.add_typer(exports.app, name="exports")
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
