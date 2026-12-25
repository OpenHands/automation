"""Render a ``table.v1`` value as a GitHub Flavored Markdown table.

One deterministic conversion, so every client that shows a table as Markdown
shows the same text. The format is the GFM tables extension
(https://github.github.com/gfm/#tables-extension-), which has no merged,
multi-line or nested cells and is why ``table.v1`` is flat.
"""

import json
import re
from typing import Any

from openhands.automation.outcome_shapes import validate_table_value


_RIGHT_ALIGNED_TYPES = {"number", "integer"}
_LINE_BREAK = re.compile(r"\r\n|[\n\r\x0b\x0c\x85\u2028\u2029]")
_MARKDOWN_SPECIAL = re.compile(r"[\\|`\[\]<>*_]")
# Percent-encoded, not backslash-escaped, so every renderer reads the same link.
_HREF_UNSAFE = re.compile(r"[()|<>`]")


def _escape(text: str) -> str:
    text = _LINE_BREAK.sub(" ", text)
    return _MARKDOWN_SPECIAL.sub(lambda match: "\\" + match.group(), text)


def _escape_href(href: str) -> str:
    return _HREF_UNSAFE.sub(lambda match: f"%{ord(match.group()):02X}", href)


def _scalar_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value)


def _cell_markdown(cell: Any) -> str:
    if not isinstance(cell, dict):
        return _escape(_scalar_text(cell))
    text = _escape(_scalar_text(cell["f"] if "f" in cell else cell["v"]))
    if "href" not in cell:
        return text
    return f"[{text}]({_escape_href(cell['href'])})"


def _row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def render_table_markdown(value: Any, columns: list[dict[str, Any]]) -> str:
    """Render ``value`` as the GFM table its key's ``columns`` describe.

    Raises ``ValueError`` when ``value`` is not a valid ``table.v1`` table for
    ``columns``, so a malformed table never reaches a reader as Markdown.
    """
    validate_table_value(value, columns, "table")
    rows = value["rows"]
    lines = [
        _row([_escape(column.get("title") or column["name"]) for column in columns]),
        _row(
            [
                "--:" if column["type"] in _RIGHT_ALIGNED_TYPES else ":--"
                for column in columns
            ]
        ),
        *(_row([_cell_markdown(cell) for cell in row]) for row in rows),
    ]
    total_rows = value.get("total_rows")
    if total_rows is not None and total_rows > len(rows):
        lines += ["", f"Showing {len(rows)} of {total_rows} rows."]
    return "\n".join(lines)
