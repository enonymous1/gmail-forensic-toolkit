"""Export the Gmail filter list as JSON (read-only).

Gmail filters are account settings, not messages, so they are not in
a Takeout — this reads them live via ``users.settings.filters.list``
and writes the response under ``exports/filters/`` in the working
directory, the same shape the labels inventory uses. Reading filters
needs the ``gmail.settings.basic`` scope; a stored token created
before that scope was added must be deleted once so the next run
re-authorizes. Nothing here creates or changes a filter.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer

from ..auth import get_gmail_service
from ..gmail_api import list_filters
from ..paths import ensure_directory, write_text_atomic
from ..services import GmailService

app = typer.Typer(help="Export the Gmail filter list as JSON.")

# Criteria keys in the order they are shown, so the one-line summary
# reads the same way for every filter.
_CRITERIA_KEYS = ("from", "to", "subject", "query", "hasAttachment", "size")
_ACTION_KEYS = ("addLabelIds", "removeLabelIds", "forwardTo")


def _describe_filter(entry: dict[str, Any]) -> str:
    """One line per filter: criteria -> actions."""
    criteria = entry.get("criteria")
    if not isinstance(criteria, dict):
        criteria = {}
    action = entry.get("action")
    if not isinstance(action, dict):
        action = {}
    parts = []
    for key in _CRITERIA_KEYS:
        if key in criteria:
            parts.append(f"{key}={criteria[key]}")
    if not parts:
        parts.append("(no criteria)")
    actions = []
    for key in _ACTION_KEYS:
        if key in action:
            value = action[key]
            if isinstance(value, list):
                value = ", ".join(str(item) for item in value)
            actions.append(f"{key}={value}")
    if not actions:
        actions.append("(no action)")
    return f"{' '.join(parts)}  ->  {'; '.join(actions)}"


def export_filters(service: GmailService, output: Path) -> int:
    """List every filter, write the response to *output*, return the count."""
    filters = list_filters(service)
    for entry in filters:
        typer.echo(_describe_filter(entry))
    ensure_directory(output.parent)
    write_text_atomic(output, json.dumps(filters, indent=2))
    typer.echo(f"\n{len(filters)} filter(s) saved to {output}")
    return len(filters)


@app.command("list")
def list_cmd(
    output: Path = typer.Option(
        Path("exports") / "filters" / "filters.json",
        "--output",
        help="Where to write the filter list JSON.",
    ),
) -> None:
    """List every filter and write the response to JSON."""
    export_filters(get_gmail_service(), output)


if __name__ == "__main__":
    app()
