"""Export the Gmail filter list as JSON (read-only) or as Gmail's
web-UI import XML.

Gmail filters are account settings, not messages, so they are not in
a Takeout — ``filters list`` reads them live via
``users.settings.filters.list`` and writes the response under
``exports/filters/`` in the working directory, the same shape the
labels inventory uses. Reading filters needs the
``gmail.settings.basic`` scope; a stored token created before that
scope was added must be deleted once so the next run re-authorizes.
Nothing here creates or changes a filter.

``filters export`` writes the same filters as Gmail's own Atom-feed
XML (``mailFilters.xml``), the format the web UI's "Import filters"
accepts. The Gmail API does not speak that format at all, so the XML
is the only way to make a filter set restorable after a bulk delete:
import creates new filters (new IDs, duplicates allowed) and
auto-creates any label named in a ``label`` property. The XML uses
label *names*; the API uses opaque label IDs, so a live filter's
``addLabelIds`` entries are resolved to names via the labels
inventory (``derived/labels/labels.json``, falling back to
``exports/labels/labels.json``) when it exists.

``filters consolidate`` is the one command here that changes
filters: it merges per-sender filters into one per-domain filter
(see ``filters_consolidate`` for the rules).
"""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import typer

from ..auth import get_gmail_service
from ..gmail_api import list_filters
from ..paths import (
    default_derived_dir,
    ensure_directory,
    first_existing,
    write_text_atomic,
)
from ..services import GmailService

logger = logging.getLogger(__name__)

app = typer.Typer(help="Export the Gmail filter list as JSON or import XML.")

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
# ``\\~``, ``\\&``, ...). The import writes the same ``filters.json``
# shape the live list writes, so the viewer Filters page works
# unchanged. A label name is used as its ``addLabelIds`` entry,
# which is also the id the from-takeout labels inventory uses, so
# the viewer resolves it to the same name. (The live list now works
# but returns only a subset of the account's filters — 346 of 999 —
# so the web-UI export is the complete source; see KNOWN_ISSUES.md.)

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
    text = source.read_text(encoding="utf-8")
    if source.suffix.lower() == ".xml":
        filters, skipped = parse_web_ui_filters_xml(text)
        skip_label = "entry"
    elif source.suffix.lower() == ".md":
        filters, skipped = parse_web_ui_filters(text)
        skip_label = "line"
    else:
        raise typer.BadParameter(
            f"unsupported filter source: {source} (use .md or .xml)"
        )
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
        typer.echo(f"  skipped {skip_label} {line_no}: {reason}")
    typer.echo(f"Saved to {output}")
    typer.echo("Snapshot from the Gmail web UI export, not live API data.")
    typer.echo(
        "A later `gmail-toolkit filters list` overwrites it with the "
        "API's list (which may be a subset — see KNOWN_ISSUES.md)."
    )
    return len(filters)


@app.command("import")
def import_cmd(
    source: Path = typer.Argument(
        ...,
        help="Markdown table or Atom-feed XML saved from the Gmail "
        "web UI Filters page.",
    ),
    output: Path = typer.Option(
        Path("exports") / "filters" / "filters.json",
        "--output",
        help="Where to write the filter list JSON.",
    ),
) -> None:
    """Import filters from a Gmail web UI export (Markdown or XML)."""
    import_filters(source, output)


# --- Import from a Gmail web-UI XML export ---------------------------------
# The web UI's "Import filters" format (mailFilters.xml): an Atom feed
# with Google Apps namespace properties, one <entry> per filter. This
# is the inverse of the export mapping above, and the complete filter
# list for the account — the live API returns only a subset (346 of
# 999, see KNOWN_ISSUES.md), so the XML export is the authoritative
# source for the viewer. A label name is used as its ``addLabelIds``
# entry, which is also the id the from-takeout labels inventory uses,
# so the viewer resolves it to the same name. Properties arrive as a
# list of pairs, not a dict: one filter can carry several ``label``
# properties, and a dict would keep only the last.

_XML_CRITERIA = ("from", "to", "subject")
_XML_ADD_LABEL = {
    "shouldStar": "STARRED",
    "shouldTrash": "TRASH",
    "shouldAlwaysMarkAsImportant": "IMPORTANT",
}
_XML_REMOVE_LABEL = {
    "shouldArchive": "INBOX",
    "shouldMarkAsRead": "UNREAD",
    "shouldNeverSpam": "SPAM",
    "shouldNeverMarkAsImportant": "IMPORTANT",
}
_XML_SIZE_UNITS = {"s_sb": "B", "s_skb": "KB", "s_smb": "MB"}


def _xml_bool(value: str | None) -> bool:
    return (value or "").strip().lower() == "true"


def _parse_xml_entry(
    props: list[tuple[str, str]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """One XML entry's properties -> (criteria, action).

    Raises ``ValueError`` on a property this parser does not know, so
    the entry is skipped rather than imported half-done.
    """
    criteria: dict[str, Any] = {}
    add: list[str] = []
    remove: list[str] = []
    forward_to: str | None = None
    size_value: str | None = None
    size_operator: str | None = None
    size_unit: str | None = None
    for name, value in props:
        if name in _XML_CRITERIA:
            criteria[name] = value
        elif name == "hasTheWord":
            criteria["query"] = value
        elif name == "doesNotHaveTheWord":
            criteria["negatedQuery"] = value
        elif name == "hasAttachment":
            criteria["hasAttachment"] = _xml_bool(value)
        elif name == "excludeChats":
            criteria["excludeChats"] = _xml_bool(value)
        elif name == "size":
            size_value = value
        elif name == "sizeOperator":
            size_operator = value
        elif name == "sizeUnit":
            size_unit = value
        elif name == "label":
            add.append(value)
        elif name in _XML_ADD_LABEL:
            if _xml_bool(value):
                add.append(_XML_ADD_LABEL[name])
        elif name == "smartLabelToApply":
            # Reverse lookup into _SMART_LABELS (defined below, in the
            # export section — resolved at call time, not import time).
            label = next(
                (key for key, val in _SMART_LABELS.items() if val == value),
                None,
            )
            if label is None:
                raise ValueError(f"unknown smart label {value!r}")
            add.append(label)
        elif name in _XML_REMOVE_LABEL:
            if _xml_bool(value):
                remove.append(_XML_REMOVE_LABEL[name])
        elif name == "forwardTo":
            forward_to = value
        else:
            raise ValueError(f"unknown property {name!r}")
    if size_value is not None:
        unit = _XML_SIZE_UNITS.get(size_unit or "s_sb", "B")
        criteria["size"] = f"{size_value} {unit}"
        criteria["sizeComparison"] = "smaller" if size_operator == "s_ss" else "larger"
    if not criteria:
        raise ValueError("no criteria")
    action: dict[str, Any] = {}
    if add:
        action["addLabelIds"] = add
    if remove:
        action["removeLabelIds"] = remove
    if forward_to is not None:
        action["forwardTo"] = forward_to
    return criteria, action


def parse_web_ui_filters_xml(
    text: str,
) -> tuple[list[dict[str, Any]], list[tuple[int, str]]]:
    """Parse a Gmail web-UI Filters export (Atom-feed XML).

    Returns ``(filters, skipped)``; ``skipped`` is a list of
    ``(entry_number, reason)`` for entries that could not be imported.
    Imported filters get ``id`` values ``imported-0001`` ... so they
    are recognisable as a web-UI snapshot, not live API data.
    """
    filters: list[dict[str, Any]] = []
    skipped: list[tuple[int, str]] = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"not a Gmail filter XML export: {exc}") from exc
    entries = root.findall(f"{{{_ATOM_NS}}}entry")
    for entry_no, entry in enumerate(entries, start=1):
        props: list[tuple[str, str]] = []
        for prop in entry.findall(f"{{{_APPS_NS}}}property"):
            name = prop.get("name")
            value = prop.get("value")
            if name is not None and value is not None:
                props.append((name, value))
        try:
            criteria, action = _parse_xml_entry(props)
        except ValueError as exc:
            skipped.append((entry_no, str(exc)))
            continue
        filters.append(
            {
                "id": f"imported-{len(filters) + 1:04d}",
                "criteria": criteria,
                "action": action,
            }
        )
    return filters, skipped


# --- Export to Gmail's web-UI XML format ---------------------------------
# The web UI's "Import filters" takes an Atom feed with Google Apps
# namespace properties. Each criterion and each action is one
# <apps:property name='...' value='...'/>. The mapping from the API's
# JSON shape to the XML properties (from Gmail's own export format,
# reverse-engineered — Google publishes no schema):
#
#   criteria.from -> from            criteria.to -> to
#   criteria.subject -> subject      criteria.query -> hasTheWord
#   criteria.negatedQuery -> doesNotHaveTheWord
#   criteria.hasAttachment -> hasAttachment
#   criteria.excludeChats -> excludeChats
#   criteria.size + sizeComparison -> size + sizeOperator + sizeUnit
#   addLabelIds STARRED -> shouldStar='true'
#   addLabelIds TRASH -> shouldTrash='true'
#   addLabelIds IMPORTANT -> shouldAlwaysMarkAsImportant='true'
#   addLabelIds CATEGORY_* -> smartLabelToApply='^smartlabel_*'
#   addLabelIds <name> -> label='<name>'
#   removeLabelIds INBOX -> shouldArchive='true'
#   removeLabelIds UNREAD -> shouldMarkAsRead='true'
#   removeLabelIds SPAM -> shouldNeverSpam='true'
#   removeLabelIds IMPORTANT -> shouldNeverMarkAsImportant='true'
#   action.forwardTo -> forwardTo
#
# The XML needs label *names*. A web-UI import already stores names
# in addLabelIds; a live API filter stores opaque IDs (``Label_123``),
# resolved to names via the labels inventory when it exists. An ID
# that cannot be resolved is skipped with a warning — writing the
# opaque ID would create a wrongly-named label on import.

_ATOM_NS = "http://www.w3.org/2005/Atom"
_APPS_NS = "http://schemas.google.com/apps/2006"

_ADD_LABEL_XML = {
    "STARRED": "shouldStar",
    "TRASH": "shouldTrash",
    "IMPORTANT": "shouldAlwaysMarkAsImportant",
}
_REMOVE_LABEL_XML = {
    "INBOX": "shouldArchive",
    "UNREAD": "shouldMarkAsRead",
    "SPAM": "shouldNeverSpam",
    "IMPORTANT": "shouldNeverMarkAsImportant",
}
_SMART_LABELS = {
    "CATEGORY_PERSONAL": "^smartlabel_personal",
    "CATEGORY_SOCIAL": "^smartlabel_social",
    "CATEGORY_PROMOTIONS": "^smartlabel_promo",
    "CATEGORY_UPDATES": "^smartlabel_notification",
    "CATEGORY_FORUMS": "^smartlabel_group",
}
_OPAQUE_LABEL_RE = re.compile(r"^Label_\d+$")
_SIZE_RE = re.compile(r"^(\d+)\s*(B|KB|MB|GB)?$", re.IGNORECASE)
_SIZE_UNITS = {"B": "s_sb", "KB": "s_skb", "MB": "s_smb"}


def _load_label_names(labels_path: Path | None) -> dict[str, str]:
    """Map label id -> name from a labels inventory, or {} when absent."""
    if labels_path is None or not labels_path.is_file():
        return {}
    try:
        data = json.loads(labels_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    names: dict[str, str] = {}
    if isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict) and "id" in entry and "name" in entry:
                names[str(entry["id"])] = str(entry["name"])
    return names


def _size_properties(size: str, comparison: str | None) -> list[tuple[str, str]]:
    """Split an API size ("5MB", "100KB", "1024") into XML properties."""
    match = _SIZE_RE.match(size.strip())
    if match is None:
        return []
    value = int(match.group(1))
    unit = (match.group(2) or "B").upper()
    if unit == "GB":
        # The XML has no GB unit; fold it into MB.
        value *= 1024
        unit = "MB"
    operator = "s_ss" if (comparison or "").lower() == "smaller" else "s_sl"
    return [
        ("size", str(value)),
        ("sizeOperator", operator),
        ("sizeUnit", _SIZE_UNITS[unit]),
    ]


def _filter_properties(
    entry: dict[str, Any], label_names: dict[str, str]
) -> tuple[list[tuple[str, str]], list[str]]:
    """The XML properties for one filter, plus warnings for skipped parts."""
    criteria = entry.get("criteria")
    if not isinstance(criteria, dict):
        criteria = {}
    action = entry.get("action")
    if not isinstance(action, dict):
        action = {}
    props: list[tuple[str, str]] = []
    warnings: list[str] = []
    for key in ("from", "to", "subject"):
        if key in criteria:
            props.append((key, str(criteria[key])))
    if "query" in criteria:
        props.append(("hasTheWord", str(criteria["query"])))
    if "negatedQuery" in criteria:
        props.append(("doesNotHaveTheWord", str(criteria["negatedQuery"])))
    if "hasAttachment" in criteria:
        props.append(
            ("hasAttachment", "true" if criteria["hasAttachment"] else "false")
        )
    if "excludeChats" in criteria:
        props.append(("excludeChats", "true" if criteria["excludeChats"] else "false"))
    if "size" in criteria:
        props.extend(
            _size_properties(str(criteria["size"]), criteria.get("sizeComparison"))
        )
    add = action.get("addLabelIds") or []
    remove = action.get("removeLabelIds") or []
    for label_id in add:
        label_id = str(label_id)
        if label_id in _ADD_LABEL_XML:
            props.append((_ADD_LABEL_XML[label_id], "true"))
        elif label_id in _SMART_LABELS:
            props.append(("smartLabelToApply", _SMART_LABELS[label_id]))
        elif label_id.startswith("CATEGORY_"):
            warnings.append(f"unmapped category label {label_id!r}")
        elif _OPAQUE_LABEL_RE.match(label_id):
            name = label_names.get(label_id)
            if name is None:
                warnings.append(f"unresolved label id {label_id!r}; skipped")
            else:
                props.append(("label", name))
        else:
            # Already a name (a web-UI import stores names).
            props.append(("label", label_id))
    for label_id in remove:
        label_id = str(label_id)
        if label_id in _REMOVE_LABEL_XML:
            props.append((_REMOVE_LABEL_XML[label_id], "true"))
    if "forwardTo" in action:
        props.append(("forwardTo", str(action["forwardTo"])))
    return props, warnings


def filters_to_xml(
    filters: list[dict[str, Any]], label_names: dict[str, str] | None = None
) -> tuple[str, list[str]]:
    """Render filters as Gmail's Atom-feed XML; returns (xml, warnings).

    Built with ElementTree, never string concatenation, so hostile
    sender/label strings are escaped structurally. Gmail ignores the
    entry ids on import (it assigns new ones), so they are sequential.
    """
    ET.register_namespace("", _ATOM_NS)
    ET.register_namespace("apps", _APPS_NS)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    feed = ET.Element(f"{{{_ATOM_NS}}}feed")
    title = ET.SubElement(feed, f"{{{_ATOM_NS}}}title")
    title.text = "Mail Filters"
    feed_id = ET.SubElement(feed, f"{{{_ATOM_NS}}}id")
    feed_id.text = "tag:mail.google.com,2008:filter"
    updated = ET.SubElement(feed, f"{{{_ATOM_NS}}}updated")
    updated.text = now
    warnings: list[str] = []
    for index, entry in enumerate(filters, start=1):
        props, entry_warnings = _filter_properties(entry, label_names or {})
        for warning in entry_warnings:
            warnings.append(f"filter {entry.get('id', index)}: {warning}")
        item = ET.SubElement(feed, f"{{{_ATOM_NS}}}entry")
        category = ET.SubElement(item, f"{{{_ATOM_NS}}}category")
        category.set("term", "filter")
        item_title = ET.SubElement(item, f"{{{_ATOM_NS}}}title")
        item_title.text = "Mail Filter"
        item_id = ET.SubElement(item, f"{{{_ATOM_NS}}}id")
        item_id.text = f"tag:mail.google.com,2008:filter:{index}"
        item_updated = ET.SubElement(item, f"{{{_ATOM_NS}}}updated")
        item_updated.text = now
        ET.SubElement(item, f"{{{_ATOM_NS}}}content")
        for name, value in props:
            prop = ET.SubElement(item, f"{{{_APPS_NS}}}property")
            prop.set("name", name)
            prop.set("value", value)
    ET.indent(feed)
    xml = ET.tostring(feed, encoding="unicode")
    return "<?xml version='1.0' encoding='UTF-8'?>\n" + xml, warnings


def _load_filters_source(source: Path) -> list[dict[str, Any]]:
    """Read filters from a .md web-UI export or a .json inventory."""
    if not source.is_file():
        raise typer.BadParameter(f"no such file: {source}")
    if source.suffix.lower() == ".md":
        filters, skipped = parse_web_ui_filters(source.read_text(encoding="utf-8"))
        for line_no, reason in skipped:
            typer.echo(f"  skipped line {line_no}: {reason}")
        return filters
    if source.suffix.lower() == ".json":
        data = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise typer.BadParameter(f"{source} is not a filter list")
        return data
    raise typer.BadParameter(f"unsupported filter source: {source} (use .md or .json)")


def export_filters_xml(
    source: Path,
    output: Path,
    labels_path: Path | None = None,
) -> int:
    """Write the filters in *source* as Gmail import XML; return count."""
    filters = _load_filters_source(source)
    label_names = _load_label_names(labels_path)
    xml, warnings = filters_to_xml(filters, label_names)
    ensure_directory(output.parent)
    write_text_atomic(output, xml)
    typer.echo(f"Exported {len(filters)} filter(s) to {output}")
    for warning in warnings:
        typer.echo(f"  warning: {warning}")
    typer.echo(
        "Import it in Gmail: Settings -> Filters and Blocked Addresses"
        " -> Import filters."
    )
    typer.echo("Import creates new filters; it does not overwrite existing ones.")
    return len(filters)


@app.command("export")
def export_cmd(
    source: Path = typer.Argument(
        ...,
        help="A filters.md web-UI export or a filters.json inventory.",
    ),
    output: Path = typer.Option(
        Path("exports") / "filters" / "mailFilters.xml",
        "--output",
        help="Where to write the Gmail import XML.",
    ),
    labels: Path | None = typer.Option(
        None,
        "--labels",
        help="Labels inventory (JSON) for resolving label IDs to names.",
    ),
) -> None:
    """Export filters as Gmail's web-UI import XML."""
    labels_path = labels
    if labels_path is None:
        new_default = default_derived_dir(Path("exports")) / "labels" / "labels.json"
        old_default = Path("exports") / "labels" / "labels.json"
        labels_path = first_existing(new_default, old_default)
        if labels_path is not None and labels_path == old_default:
            logger.info(
                "Label inventory read from %s (old location); "
                "run `exports migrate` to move it to derived/",
                labels_path,
            )
    export_filters_xml(source, output, labels_path)


@app.command("consolidate")
def consolidate(
    plan_output: Path | None = typer.Option(
        None,
        "--plan-output",
        help=(
            "Write the plan to this CSV (columns: domain, "
            "replacement_from, label, archive, never_spam, members, "
            "member_froms, gains, unmatched, status, reason, "
            "deletes_planned, creates_planned) so it can be reviewed "
            "before an apply."
        ),
    ),
    from_xml: Path | None = typer.Option(
        None,
        "--from-xml",
        help=(
            "Plan from a Gmail web-UI filter export (mailFilters.xml) "
            "instead of the live filter list: the export is the "
            "complete roster (the live list only ever returns part "
            "of it), and each member is matched to a live filter by "
            "from-address plus action. Without it, the plan is "
            "computed from the live list as before. The apply must "
            "pass the same file."
        ),
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help=(
            "Execute the plan: per domain, delete that domain's old "
            "filters, create the domain replacement, and verify it "
            "live. Without it, only the plan is printed (and "
            "written, with --plan-output) and nothing changes."
        ),
    ),
) -> None:
    """Merge per-sender filters into one filter per domain.

    Groups the live filters by the domain of their single-address
    ``from`` criterion and replaces each group with one filter
    whose criteria is the bare domain (Gmail's ``from:`` matches
    any address at the domain). A domain consolidates only when
    its filters agree on one label value (compared normalized) and
    agree on every action except never-spam, which is unioned; a
    domain that disagrees is skipped whole, and filters with extra
    criteria or a non-single-address ``from`` are left untouched.
    With ``--from-xml`` the plan is grouped from a fresh web-UI
    filter export (the complete roster) instead of the partial
    live list, and members are matched to live filters by
    from-address plus action signature. A domain that already has
    a domain filter is cleaned up instead of skipped: its covered
    per-sender stragglers are deleted, a straggler with a
    different label is kept. It defaults to the plan (printed,
    and written to CSV with ``--plan-output``); only ``--apply``
    executes it. An apply re-lists live, recomputes the plan, and
    acts only on domains still present with the same membership
    and actions, deleting each domain's old filters before
    creating its replacement (the account caps at 1,000 filters)
    and verifying the replacement live before moving on. A
    per-domain failure is skipped with a note and the run
    continues; the exit code is non-zero when anything was
    skipped or failed at apply time. Created filters apply to new
    mail only.
    """
    from ..filters_consolidate import (
        apply_consolidate_plan,
        build_consolidate_plan,
        consolidate_plan_summary,
        write_consolidate_plan_csv,
    )

    service = get_gmail_service()
    if from_xml is not None and not from_xml.is_file():
        typer.echo(f"--from-xml file not found: {from_xml}", err=True)
        raise typer.Exit(code=2)
    try:
        plan = build_consolidate_plan(service, xml_path=from_xml)
    except (OSError, ValueError) as exc:
        typer.echo(f"cannot plan from {from_xml}: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if plan_output is not None:
        written = write_consolidate_plan_csv(plan, plan_output)
        typer.echo(f"Plan written to {written}")
    for line in consolidate_plan_summary(plan):
        typer.echo(line)
    if not plan.domains and not plan.untouched:
        return
    if not apply:
        typer.echo("\nPlan only — re-run with --apply to execute it.")
        return
    typer.echo("\nApplying the plan...")
    result = apply_consolidate_plan(service, plan)
    typer.echo(
        f"\n{len(result.created)} replacement(s) created, "
        f"{result.deleted} old filter(s) deleted."
    )
    if result.skipped:
        typer.echo(f"{len(result.skipped)} skipped:")
        for note in result.skipped[:20]:
            typer.echo(f"  {note}")
        if len(result.skipped) > 20:
            typer.echo(f"  ... and {len(result.skipped) - 20} more")
    if result.failed:
        typer.echo(f"{len(result.failed)} failed:")
        for note in result.failed[:20]:
            typer.echo(f"  {note}")
        if len(result.failed) > 20:
            typer.echo(f"  ... and {len(result.failed) - 20} more")
    if result.create_failed:
        typer.echo(
            "A domain whose create failed keeps its old filters "
            "deleted: its mail arrives in the inbox unlabeled until "
            "a replacement is created — re-run to re-plan it."
        )
    if result.skipped or result.failed:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
