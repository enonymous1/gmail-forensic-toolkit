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
import re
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


# --- Import from a Gmail web-UI export -----------------------------------
# The web UI's Filters page, saved as a Markdown table: one row per
# filter, ``|  | Matches: **<criteria>** Do this: <actions> |
# editdelete |``. The criteria is ``from:(address)`` or
# ``list:(id)`` / ``list:Name``; the actions are a comma list of
# ``Skip Inbox``, ``Apply label "..."``, ``Never send it to Spam``,
# ``Star it``. Values carry Markdown backslash escapes (``\\<``,
# ``\\~``, ``\\&``, ...). This is the stopgap while the live
# ``users.settings.filters.list`` endpoint 503s for the account (see
# KNOWN_ISSUES.md): the import writes the same ``filters.json``
# shape the live list writes, so the viewer Filters page works
# unchanged, and a later successful ``filters list`` overwrites it
# with live data. A label name is used as its ``addLabelIds`` entry,
# which is also the id the from-takeout labels inventory uses, so
# the viewer resolves it to the same name.

_UNESCAPE_RE = re.compile(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~])")
_ROW_RE = re.compile(
    r"^\|\s*\|\s*Matches:\s*\*\*(?P<criteria>.+?)\*\*\s+"
    r"Do this:\s*(?P<actions>.*?)\s*\|\s*editdelete\s*\|$"
)
_LABEL_RE = re.compile(r'Apply label "(.*)"')


def _unescape_markdown(text: str) -> str:
    """Undo Markdown backslash escapes (``\\<`` -> ``<``, ...)."""
    return _UNESCAPE_RE.sub(r"\1", text)


def _parse_criteria(raw: str) -> dict[str, str]:
    """``from:(addr)`` -> ``{"from": addr}``; ``list:...`` -> query."""
    if raw.startswith("from:"):
        value = raw[len("from:") :]
        if value.startswith("(") and value.endswith(")"):
            value = value[1:-1]
        return {"from": _unescape_markdown(value)}
    if raw.startswith("list:"):
        # The API has no ``list`` criteria field; the web UI's list
        # operator is a search query.
        return {"query": _unescape_markdown(raw)}
    raise ValueError(f"unknown criteria operator in {raw!r}")


def _parse_actions(raw: str) -> dict[str, list[str]]:
    """Parse the comma list of web-UI actions into an API action dict.

    Raises ``ValueError`` on an action this parser does not know, so
    the row is skipped rather than imported half-done.
    """
    add: list[str] = []
    remove: list[str] = []
    remaining = raw
    label_match = _LABEL_RE.search(remaining)
    if label_match:
        # Greedy to the last quote: the label is the only quoted
        # thing in the actions, and it may itself contain quotes
        # (e.g. ``Retail/"Bed Bath & Beyond" <...>``).
        if remaining.count("Apply label") > 1:
            raise ValueError("multiple Apply label actions")
        add.append(_unescape_markdown(label_match.group(1)))
        remaining = remaining[: label_match.start()] + remaining[label_match.end() :]
    if "Skip Inbox" in remaining:
        remove.append("INBOX")
        remaining = remaining.replace("Skip Inbox", "", 1)
    if "Never send it to Spam" in remaining:
        remove.append("SPAM")
        remaining = remaining.replace("Never send it to Spam", "", 1)
    if "Star it" in remaining:
        add.append("STARRED")
        remaining = remaining.replace("Star it", "", 1)
    if re.sub(r"[,\s]+", "", remaining):
        raise ValueError(f"unknown action in {raw!r}")
    action: dict[str, list[str]] = {}
    if add:
        action["addLabelIds"] = add
    if remove:
        action["removeLabelIds"] = remove
    return action


def parse_web_ui_filters(
    text: str,
) -> tuple[list[dict[str, Any]], list[tuple[int, str]]]:
    """Parse a Gmail web-UI Filters export (Markdown table).

    Returns ``(filters, skipped)``; ``skipped`` is a list of
    ``(line_number, reason)`` for rows that could not be imported.
    Table chrome (the header and separator rows, and blank lines) is
    ignored silently. Imported filters get ``id`` values
    ``imported-0001`` ... so they are recognisable as a web-UI
    snapshot, not live API data.
    """
    filters: list[dict[str, Any]] = []
    skipped: list[tuple[int, str]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if "Matches:" not in line and "Do this:" not in line:
            continue
        match = _ROW_RE.match(line)
        if match is None:
            reason = (
                "no Matches criteria" if "Matches:" not in line else "unparseable row"
            )
            skipped.append((line_no, reason))
            continue
        try:
            criteria = _parse_criteria(match.group("criteria").strip())
            action = _parse_actions(match.group("actions").strip())
        except ValueError as exc:
            skipped.append((line_no, str(exc)))
            continue
        filters.append(
            {
                "id": f"imported-{len(filters) + 1:04d}",
                "criteria": criteria,
                "action": action,
            }
        )
    return filters, skipped


def import_filters(source: Path, output: Path) -> int:
    """Import filters from a web-UI export into *output*; return count."""
    if not source.is_file():
        raise typer.BadParameter(f"no such file: {source}")
    filters, skipped = parse_web_ui_filters(source.read_text(encoding="utf-8"))
    ensure_directory(output.parent)
    write_text_atomic(output, json.dumps(filters, indent=2))
    from_count = sum(1 for entry in filters if "from" in entry["criteria"])
    list_count = sum(1 for entry in filters if "query" in entry["criteria"])
    labelled = sum(1 for entry in filters if entry["action"].get("addLabelIds"))
    typer.echo(f"Imported {len(filters)} filter(s) from {source}")
    typer.echo(
        f"  {from_count} from: criteria, {list_count} list: criteria, "
        f"{labelled} apply a label"
    )
    for line_no, reason in skipped:
        typer.echo(f"  skipped line {line_no}: {reason}")
    typer.echo(f"Saved to {output}")
    typer.echo("Snapshot from the Gmail web UI export, not live API data.")
    typer.echo(
        "Re-run `gmail-toolkit filters list` when the API recovers to replace it."
    )
    return len(filters)


@app.command("import")
def import_cmd(
    source: Path = typer.Argument(
        ...,
        help="Markdown table saved from the Gmail web UI Filters page.",
    ),
    output: Path = typer.Option(
        Path("exports") / "filters" / "filters.json",
        "--output",
        help="Where to write the filter list JSON.",
    ),
) -> None:
    """Import filters from a Gmail web UI export (Markdown table)."""
    import_filters(source, output)


if __name__ == "__main__":
    app()
