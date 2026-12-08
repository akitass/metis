"""Minimal, stdlib-only YAML frontmatter parser for Markdown notes.

Handles UTF-8 BOM, CRLF/LF line endings, quoted scalars, inline comments,
inline lists (`[a, b]`), and block lists (`- item`). Intentionally small and
predictable — avoids external YAML dependencies while remaining safe for
privacy enforcement.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FrontmatterResult:
    """Result of inspecting a Markdown document for leading YAML frontmatter."""

    data: dict[str, Any]
    body: str
    has_frontmatter: bool
    closed: bool


def _strip_inline_comment(value: str) -> str:
    """Strip an unquoted `# ...` comment from a scalar value."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(value):
        if in_double:
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == '"':
                in_double = False
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = True
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or value[idx - 1].isspace():
                return value[:idx].rstrip()
    return value.rstrip()


def _parse_scalar(raw: str) -> Any:
    """Parse a single YAML scalar token into Python str/bool/None."""
    cleaned = _strip_inline_comment(raw.strip())
    if not cleaned:
        return ""

    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        try:
            decoded = json.loads(cleaned)
            if isinstance(decoded, str):
                return decoded
        except (json.JSONDecodeError, ValueError):
            pass
        return cleaned[1:-1]

    if len(cleaned) >= 2 and cleaned[0] == "'" and cleaned[-1] == "'":
        return cleaned[1:-1].replace("''", "'")

    lowered = cleaned.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in ("null", "~"):
        return None
    return cleaned


def _parse_inline_list(raw: str) -> list[Any]:
    """Parse a simple inline YAML list like `[a, "b", 'c']`."""
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []

    items: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    for ch in inner:
        if in_double:
            current.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            current.append(ch)
        elif ch == '"' and not in_single:
            in_double = True
            current.append(ch)
        elif ch == "," and not in_single and not in_double:
            items.append("".join(current))
            current = []
        else:
            current.append(ch)
    items.append("".join(current))
    return [_parse_scalar(item) for item in items if item.strip()]


def _parse_mapping_lines(lines: list[str]) -> dict[str, Any]:
    """Parse top-level `key: value` entries and simple lists from frontmatter lines."""
    data: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        # Block list item belonging to the previous key.
        if stripped.startswith("- ") or stripped == "-":
            if current_list_key is not None:
                item_raw = stripped[1:].strip()
                existing = data.get(current_list_key)
                if isinstance(existing, list):
                    existing.append(_parse_scalar(item_raw))
            continue

        # Skip nested/indented non-list lines without crashing.
        if raw_line[0].isspace():
            continue

        if ":" not in raw_line:
            current_list_key = None
            continue

        key_part, value_part = raw_line.split(":", 1)
        key = key_part.strip().lower()
        if not key:
            current_list_key = None
            continue

        val_stripped = _strip_inline_comment(value_part.strip())
        if not val_stripped:
            # Might be followed by `- item` lines; default to empty list.
            data[key] = []
            current_list_key = key
        elif val_stripped.startswith("[") and val_stripped.endswith("]"):
            data[key] = _parse_inline_list(val_stripped)
            current_list_key = None
        else:
            data[key] = _parse_scalar(value_part)
            current_list_key = None

    return data


def parse_frontmatter(text: str) -> FrontmatterResult:
    """Parse leading YAML frontmatter from Markdown text.

    Frontmatter must begin on the very first line with `---`.
    If the opening fence is never closed, `has_frontmatter=True` and
    `closed=False` are returned along with any parsed header lines so
    security-sensitive callers (e.g. privacy checks) can fail closed.
    """
    if text.startswith("\ufeff"):
        text = text[1:]

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return FrontmatterResult(
            data={},
            body=normalized,
            has_frontmatter=False,
            closed=True,
        )

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        marker = lines[idx].strip()
        if marker in ("---", "..."):
            closing_idx = idx
            break

    if closing_idx is None:
        # Unclosed frontmatter: still parse header lines up to a safe cap
        # so fail-closed privacy checks can detect `visibility: private`.
        header_lines = lines[1:101]
        return FrontmatterResult(
            data=_parse_mapping_lines(header_lines),
            body=normalized,
            has_frontmatter=True,
            closed=False,
        )

    header_lines = lines[1:closing_idx]
    body = "\n".join(lines[closing_idx + 1 :])
    return FrontmatterResult(
        data=_parse_mapping_lines(header_lines),
        body=body,
        has_frontmatter=True,
        closed=True,
    )


def is_rejected_frontmatter(data: dict[str, Any]) -> bool:
    """Return True if frontmatter marks a note as rejected (`validity: rejected` or legacy `status: rejected`)."""
    if not isinstance(data, dict):
        return False
    for key in ("validity", "status"):
        val = data.get(key)
        if isinstance(val, str) and val.strip().lower() == "rejected":
            return True
        if isinstance(val, list) and any(
            isinstance(item, str) and item.strip().lower() == "rejected"
            for item in val
        ):
            return True
    return False


def is_rejected_text(text: str) -> bool:
    """Return True if Markdown text declares `validity: rejected` or legacy `status: rejected`."""
    fm = parse_frontmatter(text)
    if not fm.has_frontmatter:
        return False
    return is_rejected_frontmatter(fm.data)
