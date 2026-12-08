"""Scoped user rules (`mind/rules.md`) and parallel-safe session handoff cards (`mind/handoff.md`).

Design invariants:
- Pure Python 3 standard library only.
- Parallel session protection: `upsert_handoff_card` updates ONLY the H2 card matching
  `<session_id[:8]>` and leaves all other sessions' cards verbatim.
- Scoped rules: `[scope: <project>]` inline tags filter rules to global + active project
  when a project is detected, or preserve all rules when no active project is known.
- Fail-closed privacy boundary: never reads/writes private, hidden, or escaping paths.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from metis._io import atomic_write_text, fence_indent_mask, split_frontmatter_lines
from metis.config import VaultConfig
from metis.frontmatter import parse_frontmatter
from metis.privacy import PrivacyGuard

HANDOFF_HEADER_SEPARATOR = " \u00b7 "

_HANDOFF_HEADING_RE = re.compile(
    r"^##\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s*\u00b7\s*(.+?)\s*\u00b7\s*([A-Za-z0-9_-]{1,32})\s*$"
)
_H2_ANY_RE = re.compile(r"^##\s+")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_TOP_BULLET_RE = re.compile(r"^(?:-|\*)\s+")
_SCOPE_TAG_RE = re.compile(r"\[scope:\s*([^\]]+)\]", re.IGNORECASE)
_DECISION_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s+)?\*\*Decision(?:\s*\(([^)]+)\))?(?::\*\*|\*\*:)\s*(.+?)\s*$",
    re.IGNORECASE,
)
_SESSION_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_WHITESPACE_RE = re.compile(r"\s+")
_GLOBAL_SCOPE_TOKENS = frozenset({"global", "all", "*"})


@dataclass(frozen=True)
class HandoffCard:
    """Single session handoff card from `mind/handoff.md`."""

    timestamp: str
    label: str
    session_id: str
    heading: str
    body: str
    raw: str

    def to_dict(self) -> dict[str, str]:
        return {
            "timestamp": self.timestamp,
            "label": self.label,
            "session_id": self.session_id,
            "heading": self.heading,
            "body": self.body,
        }


def _normalize_session_short_id(session_id: str) -> str:
    cleaned = _SESSION_SANITIZE_RE.sub("", (session_id or "").strip())
    short = cleaned[:8]
    if not short:
        raise ValueError("Handoff session_id must contain at least one alphanumeric, '_' or '-' character.")
    return short


def _clean_label(label: str) -> str:
    cleaned = _WHITESPACE_RE.sub(" ", (label or "").replace("\u00b7", "-")).strip()
    if not cleaned:
        raise ValueError("Handoff label must be a non-empty string.")
    return cleaned[:64]


def parse_handoff_cards(text: str) -> list[HandoffCard]:
    """Parse all `## YYYY-MM-DD HH:MM · <label> · <session_id[:8]>` cards from Markdown text."""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]

    _, body_lines, fm_closed = split_frontmatter_lines(lines)
    if not fm_closed:
        return []

    fence_indents = fence_indent_mask(body_lines)
    h2_starts: list[int] = [
        idx
        for idx, line in enumerate(body_lines)
        if fence_indents[idx] < 0 and _H2_ANY_RE.match(line)
    ]
    if not h2_starts:
        return []

    cards: list[HandoffCard] = []
    for pos, start in enumerate(h2_starts):
        end = h2_starts[pos + 1] if pos + 1 < len(h2_starts) else len(body_lines)
        heading_line = body_lines[start].strip()
        match = _HANDOFF_HEADING_RE.match(heading_line)
        if not match:
            continue
        card_lines = list(body_lines[start:end])
        while card_lines and not card_lines[-1].strip():
            card_lines.pop()
        body_part = "\n".join(card_lines[1:]).strip()
        raw = "\n".join(card_lines).strip()
        cards.append(
            HandoffCard(
                timestamp=match.group(1).strip(),
                label=match.group(2).strip(),
                session_id=match.group(3).strip(),
                heading=heading_line,
                body=body_part,
                raw=raw,
            )
        )
    return cards


def _sanitize_handoff_body(body: str) -> str:
    """Demote unfenced `## ` headings to `### ` and auto-close any unclosed code fence."""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").strip().split("\n")
    fence_indents = fence_indent_mask(lines)
    sanitized: list[str] = []
    for idx, line in enumerate(lines):
        if fence_indents[idx] < 0 and _H2_ANY_RE.match(line):
            sanitized.append("#" + line)
        else:
            sanitized.append(line)

    # Detect whether a fenced block remained unclosed at EOF.
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_re = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
    for line in sanitized:
        if not in_fence:
            m = fence_re.match(line)
            if m:
                marker, info = m.group(1), m.group(2)
                if marker[0] == "`" and "`" in info:
                    continue
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
        else:
            stripped = line.strip()
            if stripped and len(stripped) >= fence_len and set(stripped) == {fence_char}:
                in_fence = False
                fence_char = ""
                fence_len = 0
    if in_fence and fence_char:
        sanitized.append(fence_char * fence_len)
    return "\n".join(sanitized)


def upsert_handoff_card(
    config: VaultConfig,
    *,
    session_id: str,
    label: str,
    body: str,
    now: datetime | None = None,
) -> Path:
    """Create or update ONLY this session's card in `mind/handoff.md` without touching other sessions."""
    short_id = _normalize_session_short_id(session_id)
    clean_label = _clean_label(label)
    clean_body = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not clean_body:
        raise ValueError("Handoff card body must be non-empty.")

    guard = PrivacyGuard(config)
    handoff_path = config.handoff_file
    if guard.is_private_path(handoff_path) or guard.is_hidden_path(handoff_path):
        raise ValueError("Configured handoff file resolves inside a private or hidden path.")
    if handoff_path.exists() or handoff_path.is_symlink():
        if handoff_path.is_dir():
            raise ValueError(f"Handoff file path is a directory: {handoff_path}")
        if guard.is_private_file(handoff_path):
            raise ValueError("Configured handoff file is private or unreadable.")
        existing_text = handoff_path.read_text(encoding="utf-8-sig")
    else:
        existing_text = ""

    if guard.is_private_text(clean_body):
        raise ValueError("Cannot write private visibility frontmatter into handoff card.")

    safe_body = _sanitize_handoff_body(clean_body)
    ts = (now if now is not None else datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M")
    new_heading = f"## {ts}{HANDOFF_HEADER_SEPARATOR}{clean_label}{HANDOFF_HEADER_SEPARATOR}{short_id}"
    new_card_lines = [new_heading, *safe_body.split("\n")]

    if not existing_text.strip():
        rendered = "\n".join(["# Session Handoff", "", *new_card_lines]) + "\n"
        atomic_write_text(handoff_path, rendered)
        return handoff_path

    normalized = existing_text.replace("\r\n", "\n").replace("\r", "\n")
    all_lines = normalized.split("\n")
    if all_lines and all_lines[-1] == "":
        all_lines = all_lines[:-1]

    fm_lines, body_lines, fm_closed = split_frontmatter_lines(all_lines)
    if not fm_closed:
        raise ValueError("Cannot update handoff file with unclosed YAML frontmatter.")

    fence_indents = fence_indent_mask(body_lines)
    h2_starts = [
        idx
        for idx, line in enumerate(body_lines)
        if fence_indents[idx] < 0 and _H2_ANY_RE.match(line)
    ]

    replaced = False
    target_lower = short_id.lower()
    for pos, start in enumerate(h2_starts):
        end = h2_starts[pos + 1] if pos + 1 < len(h2_starts) else len(body_lines)
        match = _HANDOFF_HEADING_RE.match(body_lines[start].strip())
        if match and match.group(3).strip().lower() == target_lower:
            trailing_blank = [""] if end < len(body_lines) else []
            body_lines = body_lines[:start] + new_card_lines + trailing_blank + body_lines[end:]
            replaced = True
            break

    if not replaced:
        while body_lines and not body_lines[-1].strip():
            body_lines.pop()
        if body_lines:
            body_lines.append("")
        body_lines.extend(new_card_lines)

    out_lines = [*fm_lines, *body_lines]
    rendered = "\n".join(out_lines).rstrip("\n") + "\n"
    atomic_write_text(handoff_path, rendered)
    return handoff_path


def extract_handoff_decisions(card_text: str) -> list[tuple[str, str]]:
    """Extract `(tag, decision_text)` tuples from `**Decision:**` / `**Decision (tag):**` lines."""
    normalized = (card_text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    fence_indents = fence_indent_mask(lines)
    decisions: list[tuple[str, str]] = []
    for idx, line in enumerate(lines):
        if fence_indents[idx] >= 0:
            continue
        match = _DECISION_LINE_RE.match(line)
        if not match:
            continue
        tag = _WHITESPACE_RE.sub(" ", (match.group(1) or "").strip())
        text = _WHITESPACE_RE.sub(" ", match.group(2).strip())
        if text:
            decisions.append((tag, text))
    return decisions


def _parse_scope_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _SCOPE_TAG_RE.finditer(text):
        for raw_part in match.group(1).split(","):
            tok = raw_part.strip().lower()
            if tok and tok not in tokens:
                tokens.append(tok)
    return tokens


def extract_rule_scopes(rules_body: str) -> tuple[str, ...]:
    """Return all non-global project scope names declared via `[scope: ...]` in `rules_body`."""
    normalized = (rules_body or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    fence_indents = fence_indent_mask(lines)
    scopes: list[str] = []
    for idx, line in enumerate(lines):
        if fence_indents[idx] >= 0:
            continue
        for tok in _parse_scope_tokens(line):
            if tok not in _GLOBAL_SCOPE_TOKENS and tok not in scopes:
                scopes.append(tok)
    return tuple(scopes)


def _scope_matches(scopes: list[str], active_lower: str) -> bool:
    if not scopes:
        return True
    return any(tok in _GLOBAL_SCOPE_TOKENS or tok == active_lower for tok in scopes)


def filter_rules_for_project(rules_body: str, active_project: str | None) -> str:
    """Filter `mind/rules.md` body to global + matching `[scope: <project>]` items.

    When `active_project` is None or empty, all rules are preserved unchanged.
    """
    cleaned_body = (rules_body or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned_body or not active_project or not active_project.strip():
        return cleaned_body

    active_lower = active_project.strip().lower()
    lines = cleaned_body.split("\n")
    fence_indents = fence_indent_mask(lines)

    # Group into logical units: (kind, block_lines, unfenced_lines).
    units: list[tuple[str, list[str], list[str]]] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if fence_indents[i] >= 0:
            block = [line]
            i += 1
            while i < n and fence_indents[i] >= 0:
                block.append(lines[i])
                i += 1
            units.append(("fence", block, []))
            continue

        if not line.strip():
            units.append(("blank", [line], []))
            i += 1
            continue

        if _HEADING_RE.match(line):
            units.append(("heading", [line], [line]))
            i += 1
            continue

        if _TOP_BULLET_RE.match(line):
            block = [line]
            unfenced = [line]
            i += 1
            while i < n:
                nxt = lines[i]
                if fence_indents[i] > 0:
                    block.append(nxt)
                    i += 1
                    continue
                if fence_indents[i] < 0 and nxt.strip() and nxt[0].isspace():
                    block.append(nxt)
                    unfenced.append(nxt)
                    i += 1
                    continue
                if fence_indents[i] < 0 and not nxt.strip():
                    look = i + 1
                    while look < n and fence_indents[look] < 0 and not lines[look].strip():
                        look += 1
                    if look < n and (
                        fence_indents[look] > 0
                        or (fence_indents[look] < 0 and lines[look][0].isspace())
                    ):
                        block.append(nxt)
                        i += 1
                        continue
                break
            while len(block) > 1 and not block[-1].strip():
                block.pop()
            units.append(("item", block, unfenced))
            continue

        units.append(("item", [line], [line]))
        i += 1

    # Filter units by scope, propagating unmatched heading scopes down to child sections.
    kept_units: list[tuple[str, list[str]]] = []
    excluded_heading_level: int | None = None
    for kind, block, unfenced in units:
        if kind == "heading":
            m_head = _HEADING_RE.match(block[0])
            level = len(m_head.group(1)) if m_head else 6
            if excluded_heading_level is not None and level <= excluded_heading_level:
                excluded_heading_level = None
            if excluded_heading_level is not None:
                continue
            heading_scopes = _parse_scope_tokens(block[0])
            if _scope_matches(heading_scopes, active_lower):
                kept_units.append((kind, block))
            else:
                excluded_heading_level = level
            continue

        if excluded_heading_level is not None:
            continue

        if kind == "item":
            first_line_scopes = _parse_scope_tokens(unfenced[0]) if unfenced else []
            all_scopes = first_line_scopes or _parse_scope_tokens("\n".join(unfenced))
            if _scope_matches(all_scopes, active_lower):
                kept_units.append((kind, block))
        else:
            kept_units.append((kind, block))

    # Prune headings that have no kept rule items beneath them before the next heading of same/higher level.
    pruned: list[tuple[str, list[str]]] = []
    for idx, (kind, block) in enumerate(kept_units):
        if kind != "heading":
            pruned.append((kind, block))
            continue
        m_cur = _HEADING_RE.match(block[0])
        cur_level = len(m_cur.group(1)) if m_cur else 6
        has_content = False
        for nxt_kind, nxt_block in kept_units[idx + 1 :]:
            if nxt_kind == "heading":
                m_nxt = _HEADING_RE.match(nxt_block[0])
                nxt_level = len(m_nxt.group(1)) if m_nxt else 6
                if nxt_level <= cur_level:
                    break
                continue
            if nxt_kind == "item":
                has_content = True
                break
        if has_content:
            pruned.append((kind, block))

    out_lines: list[str] = []
    blank_run = 0
    for kind, block in pruned:
        if kind == "blank":
            if not out_lines:
                continue
            blank_run += 1
            if blank_run <= 1:
                out_lines.append("")
            continue
        blank_run = 0
        out_lines.extend(block)

    while out_lines and not out_lines[-1].strip():
        out_lines.pop()
    return "\n".join(out_lines)


def _collect_known_projects(config: VaultConfig, guard: PrivacyGuard) -> dict[str, str]:
    """Return `{lower_name: canonical_name}` from public `projects_dir` entries and `rules.md` scopes."""
    known: dict[str, str] = {}

    projects_dir = config.projects_dir
    if projects_dir.is_dir() and not guard.is_private_path(projects_dir) and not guard.is_hidden_path(projects_dir):
        try:
            for entry in sorted(projects_dir.iterdir(), key=lambda p: p.name.lower()):
                if entry.name.startswith("."):
                    continue
                if guard.is_private_path(entry):
                    continue
                if entry.is_dir():
                    known.setdefault(entry.name.lower(), entry.name)
                elif entry.is_file() and entry.suffix.lower() == ".md":
                    if not guard.is_private_file(entry):
                        known.setdefault(entry.stem.lower(), entry.stem)
        except OSError:
            pass

    if config.rules_file.is_file():
        rules_text = guard.read_public_text(config.rules_file)
        if rules_text is not None:
            rules_body = parse_frontmatter(rules_text).body
            for scope in extract_rule_scopes(rules_body):
                known.setdefault(scope.lower(), scope)

    return known


def detect_active_project(
    config: VaultConfig,
    *,
    candidates: tuple[str, ...] = (),
    query: str = "",
    explicit_project: str = "",
) -> str | None:
    """Detect the active project from explicit hint, path candidates, or unambiguous prompt query.

    Returns `None` when no active project can be determined unambiguously so callers can
    safely fall back to loading all rules.
    """
    if explicit_project and explicit_project.strip():
        return explicit_project.strip()

    guard = PrivacyGuard(config)
    known = _collect_known_projects(config, guard)
    projects_dir_resolved = config.projects_dir.resolve()
    vault_root_resolved = config.vault_root.resolve()

    # 1. Check path candidates (`cwd`, `workspacePaths`, etc.).
    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            continue
        try:
            cand = Path(raw).expanduser().resolve()
        except (OSError, ValueError):
            continue
        # 1a. Inside `<vault>/<projects_dir>/<project>/...`
        try:
            rel = cand.relative_to(projects_dir_resolved)
            if rel.parts:
                proj = rel.parts[0]
                if not proj.startswith("."):
                    candidate_dir = projects_dir_resolved / proj
                    if not guard.is_private_path(candidate_dir):
                        if candidate_dir.is_file():
                            if not guard.is_private_file(candidate_dir):
                                return Path(proj).stem
                        else:
                            return proj
        except ValueError:
            pass

        # 1b. External workspace folder whose basename matches a known project / rule scope
        if cand != vault_root_resolved:
            base_lower = cand.name.lower()
            if base_lower in known:
                return known[base_lower]

    # 2. Unambiguous whole-token match in prompt/query text.
    if query and query.strip() and known:
        matches: list[str] = []
        for lower_name, canonical in known.items():
            pattern = re.compile(
                rf"(?<![A-Za-z0-9_-]){re.escape(lower_name)}(?![A-Za-z0-9_-])",
                re.IGNORECASE,
            )
            if pattern.search(query):
                matches.append(canonical)
        if len(matches) == 1:
            return matches[0]

    return None
