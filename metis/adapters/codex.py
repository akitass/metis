"""OpenAI Codex harness adapter (`.codex/hooks.json`, `.codex/config.toml`, and event translation).

Schema references (verified against `openai/codex`):
- `.codex/hooks.json` parses into `HooksFile { description?: string, hooks: HookEventsToml }`
  with `#[serde(deny_unknown_fields)]` at the root and matcher-group wrappers
  (`{"matcher": "", "hooks": [{"type": "command", "command": "...", "timeout": 10}]}`)
  under `SessionStart`, `UserPromptSubmit`, and `Stop`.
- `.codex/config.toml` must enable `[features]` -> `hooks = true` for Codex to execute
  lifecycle hooks.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

from metis._io import atomic_write_text
from metis.adapters import (
    NormalizedPreCompactEvent,
    NormalizedPreInvocationEvent,
    NormalizedSessionStartEvent,
    NormalizedStopEvent,
    clean_prompt_query,
    parse_pre_compact_payload,
    payload_session_id,
    payload_transcript_path,
    extract_stop_edit_hints,
    format_python_command_for_shell,
)

CODEX_HOOK_MARKER = "metis hook"
CODEX_EXPECTED_EVENTS: tuple[str, ...] = ("SessionStart", "UserPromptSubmit", "Stop")
CODEX_ALLOWED_ROOT_KEYS: frozenset[str] = frozenset({"hooks", "description"})

_HOOKS_KEY_RE = re.compile(
    r"""^(?P<indent>[ \t]*)(?P<key>(?:hooks|"hooks"|'hooks'))(?P<eq>[ \t]*=[ \t]*)(?P<val>.*)$"""
)
_DOTTED_FEATURES_HOOKS_RE = re.compile(
    r"""^(?P<indent>[ \t]*)(?P<key>(?:features|"features"|'features')\s*\.\s*(?:hooks|"hooks"|'hooks'))(?P<eq>[ \t]*=[ \t]*)(?P<val>.*)$"""
)
_DOTTED_FEATURES_ANY_RE = re.compile(
    r"""^[ \t]*(?:features|"features"|'features')\s*\."""
)
_INLINE_FEATURES_RE = re.compile(
    r"""^(?P<indent>[ \t]*)(?P<key>(?:features|"features"|'features'))(?P<eq>[ \t]*=[ \t]*)\{(?P<body>.*)\}[ \t]*$"""
)
_META_SANITIZE_RE = re.compile(r"[\r\n\t`]+")


def _sanitize_meta(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return _META_SANITIZE_RE.sub(" ", raw).strip()


def _first_clean_query(payload: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        cleaned = clean_prompt_query(payload.get(key))
        if cleaned:
            return cleaned
    return ""


def _extract_candidates(payload: dict[str, Any]) -> tuple[str, ...]:
    if not isinstance(payload, dict):
        return ()
    out: list[str] = []
    cwd_val = payload.get("cwd")
    if isinstance(cwd_val, str) and cwd_val.strip():
        out.append(cwd_val)
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for item in ws_paths:
            if isinstance(item, str) and item.strip() and item not in out:
                out.append(item)
    return tuple(out)


class CodexAdapter:
    """Translates OpenAI Codex lifecycle hooks (`SessionStart`, `UserPromptSubmit`, `Stop`)."""

    name = "codex"

    def parse_session_start(self, payload: dict[str, Any]) -> NormalizedSessionStartEvent:
        session_id = ""
        if isinstance(payload, dict):
            session_id = _sanitize_meta(
                payload.get("session_id") or payload.get("conversationId") or ""
            )
        return NormalizedSessionStartEvent(
            vault_candidates=_extract_candidates(payload),
            session_id=session_id,
            transcript_path=payload_transcript_path(payload),
        )

    def format_session_start(self, context: str) -> dict[str, Any]:
        if not context.strip():
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context,
            }
        }

    def parse_pre_invocation(self, payload: dict[str, Any]) -> NormalizedPreInvocationEvent:
        if not isinstance(payload, dict):
            return NormalizedPreInvocationEvent()
        query = _first_clean_query(payload, ("prompt", "lastUserInput", "query"))
        # Codex's `UserPromptSubmit` fires once per user prompt submission.
        return NormalizedPreInvocationEvent(
            query=query,
            is_first_turn=True,
            vault_candidates=_extract_candidates(payload),
            session_id=payload_session_id(payload),
            transcript_path=payload_transcript_path(payload),
        )

    def format_pre_invocation(self, context: str) -> dict[str, Any]:
        if not context.strip():
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": context,
            }
        }

    def parse_stop(self, payload: dict[str, Any]) -> NormalizedStopEvent:
        if not isinstance(payload, dict):
            return NormalizedStopEvent()
        session_id = _sanitize_meta(
            payload.get("session_id") or payload.get("conversationId") or ""
        )
        summary = ""
        for key in ("last_assistant_message", "summary", "lastUserInput"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                summary = val.strip()
                break
        reason = _sanitize_meta(
            payload.get("reason") or payload.get("terminationReason") or ""
        )
        edited_files, has_edits, last_edit_at, transcript_path = extract_stop_edit_hints(payload)
        return NormalizedStopEvent(
            session_id=session_id,
            summary=summary,
            reason=reason,
            is_continuation=(
                payload.get("stop_hook_active") is True
                or payload.get("continuationActive") is True
            ),
            vault_candidates=_extract_candidates(payload),
            edited_files=edited_files,
            has_edits=has_edits,
            last_edit_at=last_edit_at,
            transcript_path=transcript_path,
        )

    def format_stop_block(self, reason: str) -> dict[str, Any]:
        if not reason.strip():
            return {}
        return {
            "decision": "block",
            "reason": reason,
        }

    def parse_pre_compact(self, payload: dict[str, Any]) -> NormalizedPreCompactEvent:
        return parse_pre_compact_payload(payload, _extract_candidates(payload))

    def format_pre_compact(self, reminder: str) -> str:
        # Mirrors the Claude-compatible command-hook contract: plain stdout feeds the
        # compaction summary. Not installed into `.codex/hooks.json` (strict schema).
        return reminder if reminder.strip() else ""


def build_codex_hooks_config(
    *,
    python_cmd: str | None = None,
    timeout: int = 10,
    extra_args: str = "",
) -> dict[str, Any]:
    """Build the Metis `.codex/hooks.json` structure (root `hooks` + matcher groups).

    `extra_args` (e.g. bridge `--vault ... --project ... --bridged`) is appended to every command.
    """
    py = format_python_command_for_shell(python_cmd)
    extra_args = f" {extra_args.strip()}" if extra_args.strip() else ""
    return {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{py} -m metis hook session-start --adapter codex{extra_args}",
                            "timeout": timeout,
                        }
                    ],
                }
            ],
            "UserPromptSubmit": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{py} -m metis hook pre-invocation --adapter codex{extra_args}",
                            "timeout": timeout,
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{py} -m metis hook stop --adapter codex{extra_args}",
                            "timeout": timeout,
                        }
                    ],
                }
            ],
        }
    }


def _is_metis_hook_handler(handler: Any) -> bool:
    return isinstance(handler, dict) and CODEX_HOOK_MARKER in str(handler.get("command", ""))


def is_metis_codex_entry(entry: Any) -> bool:
    """Return True if a Codex matcher group contains at least one Metis hook command."""
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(_is_metis_hook_handler(h) for h in hooks)


def _strip_metis_handlers_from_group(entry: Any) -> tuple[bool, Any]:
    """Return `(keep_entry, cleaned_entry)` preserving user handlers and repairing flat Metis entries."""
    if not isinstance(entry, dict):
        return True, entry
    # Strip legacy/broken flat Metis handlers so re-running setup repairs `.codex/hooks.json`.
    if _is_metis_hook_handler(entry):
        return False, None
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return True, entry
    if not any(_is_metis_hook_handler(h) for h in hooks):
        return True, entry
    remaining = [h for h in hooks if not _is_metis_hook_handler(h)]
    if not remaining:
        return False, None
    cleaned = dict(entry)
    cleaned["hooks"] = remaining
    return True, cleaned


def merge_codex_hooks_config(
    existing: dict[str, Any] | None,
    *,
    python_cmd: str | None = None,
    timeout: int = 10,
    extra_args: str = "",
) -> dict[str, Any]:
    """Idempotently merge Metis hooks into an existing `.codex/hooks.json` dict."""
    merged: dict[str, Any] = {}
    if isinstance(existing, dict):
        for key, val in existing.items():
            merged[key] = val

    existing_hooks = merged.get("hooks")
    hooks_section = dict(existing_hooks) if isinstance(existing_hooks, dict) else {}
    desired_hooks = build_codex_hooks_config(
        python_cmd=python_cmd, timeout=timeout, extra_args=extra_args
    )["hooks"]

    for event_name, desired_entries in desired_hooks.items():
        current_list = hooks_section.get(event_name)
        preserved: list[Any] = []
        if isinstance(current_list, list):
            for item in current_list:
                keep, cleaned = _strip_metis_handlers_from_group(item)
                if keep:
                    preserved.append(cleaned)
        hooks_section[event_name] = [*preserved, *desired_entries]

    merged["hooks"] = hooks_section
    return merged


def _scan_toml_line(
    line: str,
    multiline_delim: str | None,
    bracket_depth: int,
    brace_depth: int,
) -> tuple[str, str, str | None, int, int]:
    """Scan a TOML line tracking multiline strings, inline comments, and bracket/brace nesting.

    Returns `(code_part, comment_part, next_multiline_delim, next_bracket_depth, next_brace_depth)`.
    """
    n = len(line)
    i = 0
    in_single = False
    in_double = False
    delim = multiline_delim
    b_depth = bracket_depth
    c_depth = brace_depth

    while i < n:
        ch = line[i]
        if delim is not None:
            if delim == '"""':
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if line[i : i + 3] == '"""':
                    delim = None
                    i += 3
                    continue
            else:  # '''
                if line[i : i + 3] == "'''":
                    delim = None
                    i += 3
                    continue
            i += 1
            continue

        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue

        if ch == "#":
            return line[:i], line[i:], None, b_depth, c_depth
        if line[i : i + 3] == '"""':
            delim = '"""'
            i += 3
            continue
        if line[i : i + 3] == "'''":
            delim = "'''"
            i += 3
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == "[":
            b_depth += 1
        elif ch == "]":
            b_depth = max(0, b_depth - 1)
        elif ch == "{":
            c_depth += 1
        elif ch == "}":
            c_depth = max(0, c_depth - 1)
        i += 1

    return line, "", delim, b_depth, c_depth


def _parse_table_header_name(code: str) -> str | None:
    """Quote-aware parser returning normalized TOML table header name or `None`.

    Must only be called on lines starting at top-level nesting (`bracket_depth == 0`,
    `brace_depth == 0`, outside multiline strings). Handles quoted keys containing
    brackets such as `["section[1]"]` and array-of-tables headers `[[items]]`.
    """
    stripped = code.strip()
    if not stripped.startswith("["):
        return None
    is_array = stripped.startswith("[[")
    open_len = 2 if is_array else 1
    close_seq = "]]" if is_array else "]"
    if not stripped.endswith(close_seq) or len(stripped) <= open_len * 2:
        return None

    inner = stripped[open_len:-open_len]
    # Verify that no unquoted closing bracket appears prematurely before the end.
    in_single = False
    in_double = False
    i = 0
    while i < len(inner):
        ch = inner[i]
        if in_double:
            if ch == "\\" and i + 1 < len(inner):
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch in ("[", "]"):
                return None
        i += 1

    if in_single or in_double:
        return None

    cleaned = inner.strip()
    if not cleaned:
        return None
    if is_array:
        return f"[[{cleaned}]]"
    # Validate header via tomllib to decode quoted single-segment keys like ["features"] accurately.
    try:
        parsed = tomllib.loads(f"[{cleaned}]\n")
    except tomllib.TOMLDecodeError:
        return None
    # Walk single-key table path (e.g. `{"features": {}}` -> `"features"`).
    parts: list[str] = []
    node: Any = parsed
    while isinstance(node, dict) and len(node) == 1:
        k, v = next(iter(node.items()))
        parts.append(k)
        node = v
    return ".".join(parts) if parts else cleaned


def _split_inline_table_entries(body: str) -> list[str]:
    """Split a TOML inline-table body into top-level `key = value` segments (quote/nesting-aware)."""
    entries: list[str] = []
    start = 0
    in_single = False
    in_double = False
    b_depth = 0
    c_depth = 0
    i = 0
    n = len(body)

    while i < n:
        ch = body[i]
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "[":
                b_depth += 1
            elif ch == "]":
                b_depth = max(0, b_depth - 1)
            elif ch == "{":
                c_depth += 1
            elif ch == "}":
                c_depth = max(0, c_depth - 1)
            elif ch == "," and b_depth == 0 and c_depth == 0:
                seg = body[start:i].strip()
                if seg:
                    entries.append(seg)
                start = i + 1
        i += 1

    tail = body[start:].strip()
    if tail:
        entries.append(tail)
    return entries


def _update_inline_features_table(body: str) -> str:
    """Return updated inline-table body with top-level `hooks = true` (quote/nesting-aware)."""
    entries = _split_inline_table_entries(body)
    if not entries:
        return " hooks = true "

    updated: list[str] = []
    found_hooks = False
    for entry in entries:
        eq_idx = -1
        in_single = False
        in_double = False
        i = 0
        while i < len(entry):
            ch = entry[i]
            if in_double:
                if ch == "\\" and i + 1 < len(entry):
                    i += 2
                    continue
                if ch == '"':
                    in_double = False
            elif in_single:
                if ch == "'":
                    in_single = False
            else:
                if ch == '"':
                    in_double = True
                elif ch == "'":
                    in_single = True
                elif ch == "=":
                    eq_idx = i
                    break
            i += 1

        if eq_idx != -1:
            raw_key = entry[:eq_idx].strip()
            norm_key = raw_key
            if len(norm_key) >= 2 and norm_key[0] == norm_key[-1] and norm_key[0] in ('"', "'"):
                norm_key = norm_key[1:-1]
            if norm_key == "hooks" and not found_hooks:
                updated.append(f"{raw_key} = true")
                found_hooks = True
                continue
        updated.append(entry)

    if not found_hooks:
        updated.append("hooks = true")
    return " " + ", ".join(updated) + " "


def _verify_toml_features_hooks(text: str) -> None:
    parsed = tomllib.loads(text)
    features = parsed.get("features")
    if not isinstance(features, dict) or features.get("hooks") is not True:
        raise ValueError("Failed to verify [features] hooks = true in .codex/config.toml.")


def ensure_codex_config_toml(existing_text: str | None) -> str:
    """Ensure `[features]` has `hooks = true` in `.codex/config.toml` without losing user settings.

    Raises `ValueError` if existing content is invalid TOML or defines `features` as a non-table.
    """
    if existing_text is None or not existing_text.strip():
        return "[features]\nhooks = true\n"

    newline = "\r\n" if "\r\n" in existing_text else "\n"
    clean = existing_text.lstrip("\ufeff")
    normalized = clean.replace("\r\n", "\n").replace("\r", "\n")

    try:
        parsed = tomllib.loads(normalized)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid TOML in .codex/config.toml: {exc}") from exc

    features_val = parsed.get("features")
    if features_val is not None and not isinstance(features_val, dict):
        raise ValueError(
            "Invalid .codex/config.toml: 'features' must be a table to enable hooks = true."
        )
    if isinstance(features_val, dict) and features_val.get("hooks") is True:
        # Already enabled — preserve user file verbatim (idempotent).
        return clean

    lines = normalized.split("\n")
    if normalized.endswith("\n"):
        lines = lines[:-1]

    multiline_delim: str | None = None
    bracket_depth = 0
    brace_depth = 0
    current_table: str | None = None
    features_header_idx: int | None = None
    features_end_idx: int | None = None
    features_hooks_span: tuple[int, int] | None = None
    dotted_hooks_span: tuple[int, int] | None = None
    last_dotted_features_end_idx: int | None = None
    inline_features_line_idx: int | None = None

    active_stmt_kind: str | None = None
    active_stmt_start = -1

    for idx, line in enumerate(lines):
        at_statement_start = multiline_delim is None and bracket_depth == 0 and brace_depth == 0
        code, _comment, multiline_delim, bracket_depth, brace_depth = _scan_toml_line(
            line,
            multiline_delim,
            bracket_depth,
            brace_depth,
        )
        statement_complete = multiline_delim is None and bracket_depth == 0 and brace_depth == 0

        if not at_statement_start:
            if statement_complete and active_stmt_kind is not None:
                if active_stmt_kind == "features_hooks":
                    features_hooks_span = (active_stmt_start, idx)
                elif active_stmt_kind == "dotted_hooks":
                    dotted_hooks_span = (active_stmt_start, idx)
                    last_dotted_features_end_idx = idx
                elif active_stmt_kind == "dotted_any":
                    last_dotted_features_end_idx = idx
                active_stmt_kind = None
                active_stmt_start = -1
            continue

        header_name = _parse_table_header_name(code) if statement_complete else None
        if header_name is not None:
            if current_table == "features" and features_end_idx is None:
                features_end_idx = idx
            current_table = header_name
            if header_name == "features" and features_header_idx is None:
                features_header_idx = idx
            continue

        if current_table == "features":
            if _HOOKS_KEY_RE.match(code):
                if statement_complete:
                    features_hooks_span = (idx, idx)
                else:
                    active_stmt_kind = "features_hooks"
                    active_stmt_start = idx
        elif current_table is None:
            if _DOTTED_FEATURES_HOOKS_RE.match(code):
                if statement_complete:
                    dotted_hooks_span = (idx, idx)
                    last_dotted_features_end_idx = idx
                else:
                    active_stmt_kind = "dotted_hooks"
                    active_stmt_start = idx
            elif _DOTTED_FEATURES_ANY_RE.match(code):
                if statement_complete:
                    last_dotted_features_end_idx = idx
                else:
                    active_stmt_kind = "dotted_any"
                    active_stmt_start = idx
            elif statement_complete and _INLINE_FEATURES_RE.match(code):
                inline_features_line_idx = idx

    if features_header_idx is not None and features_end_idx is None:
        features_end_idx = len(lines)

    updated_lines = list(lines)

    if features_header_idx is not None:
        if features_hooks_span is not None:
            start_idx, end_idx = features_hooks_span
            code, comment, _, _, _ = _scan_toml_line(updated_lines[start_idx], None, 0, 0)
            match = _HOOKS_KEY_RE.match(code)
            assert match is not None
            # Preserve inline comment only for single-line replacements.
            suffix = f" {comment}" if (start_idx == end_idx and comment) else ""
            replacement = (
                f"{match.group('indent')}{match.group('key')}{match.group('eq')}true{suffix}"
            )
            updated_lines[start_idx : end_idx + 1] = [replacement]
        else:
            assert features_end_idx is not None
            insert_at = features_end_idx
            while insert_at > features_header_idx + 1 and not updated_lines[insert_at - 1].strip():
                insert_at -= 1
            updated_lines.insert(insert_at, "hooks = true")
    elif dotted_hooks_span is not None:
        start_idx, end_idx = dotted_hooks_span
        code, comment, _, _, _ = _scan_toml_line(updated_lines[start_idx], None, 0, 0)
        match = _DOTTED_FEATURES_HOOKS_RE.match(code)
        assert match is not None
        suffix = f" {comment}" if (start_idx == end_idx and comment) else ""
        replacement = (
            f"{match.group('indent')}{match.group('key')}{match.group('eq')}true{suffix}"
        )
        updated_lines[start_idx : end_idx + 1] = [replacement]
    elif inline_features_line_idx is not None:
        code, comment, _, _, _ = _scan_toml_line(
            updated_lines[inline_features_line_idx], None, 0, 0
        )
        match = _INLINE_FEATURES_RE.match(code)
        assert match is not None
        new_body = _update_inline_features_table(match.group("body"))
        suffix = f" {comment}" if comment else ""
        updated_lines[inline_features_line_idx] = (
            f"{match.group('indent')}{match.group('key')}{match.group('eq')}{{{new_body}}}{suffix}"
        )
    elif last_dotted_features_end_idx is not None:
        updated_lines.insert(last_dotted_features_end_idx + 1, "features.hooks = true")
    else:
        if updated_lines and updated_lines[-1].strip():
            updated_lines.append("")
        updated_lines.append("[features]")
        updated_lines.append("hooks = true")

    result_lf = "\n".join(updated_lines) + "\n"
    _verify_toml_features_hooks(result_lf)
    if newline == "\r\n":
        return result_lf.replace("\n", "\r\n")
    return result_lf


def inspect_codex_config_toml_readonly(path: Path) -> dict[str, Any]:
    """Read-only inspection of `.codex/config.toml` for `[features] hooks = true`."""
    info: dict[str, Any] = {
        "config_toml_path": str(path),
        "config_toml_exists": False,
        "config_toml_valid": True,
        "features_hooks_enabled": False,
        "issues": [],
    }
    if path.is_symlink() and not path.exists():
        info["config_toml_exists"] = True
        info["config_toml_valid"] = False
        info["issues"].append(f"Codex config.toml path is a broken symlink: {path}")
        return info
    if not path.exists():
        info["issues"].append(
            f"Codex hooks require [features] hooks = true in {path}, but the file does not exist."
        )
        return info
    if path.is_dir():
        info["config_toml_exists"] = True
        info["config_toml_valid"] = False
        info["issues"].append(f"Codex config.toml path is a directory, expected TOML file: {path}")
        return info

    info["config_toml_exists"] = True
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        info["config_toml_valid"] = False
        info["issues"].append(f"Could not read {path}: {exc}")
        return info

    try:
        parsed = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        info["config_toml_valid"] = False
        info["issues"].append(f"Invalid TOML in {path}: {exc}")
        return info

    features = parsed.get("features")
    if isinstance(features, dict) and features.get("hooks") is True:
        info["features_hooks_enabled"] = True
        return info

    info["issues"].append(
        f"Codex feature flag [features] hooks = true is not enabled in {path}."
    )
    return info


def _read_existing_hooks_json(path: Path) -> tuple[dict[str, Any], str | None]:
    if not path.exists():
        return {}, None
    if path.is_dir():
        raise ValueError(f"Codex hooks path is a directory, expected JSON file: {path}")
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid JSON in {path}: root value must be a JSON object.")
    return parsed, raw_text


def install_codex_adapter(
    vault_root: Path,
    *,
    python_cmd: str | None = None,
    timeout: int = 10,
) -> list[Path]:
    """Non-destructively install `.codex/hooks.json` and enable `[features] hooks = true`."""
    root = Path(vault_root).expanduser().resolve()
    codex_dir = root / ".codex"
    hooks_path = codex_dir / "hooks.json"
    config_path = codex_dir / "config.toml"

    existing_hooks, existing_hooks_text = _read_existing_hooks_json(hooks_path)
    merged_hooks = merge_codex_hooks_config(
        existing_hooks,
        python_cmd=python_cmd,
        timeout=timeout,
    )
    rendered_hooks = json.dumps(merged_hooks, indent=2, ensure_ascii=False) + "\n"

    existing_toml: str | None = None
    if config_path.is_dir():
        raise ValueError(f"Codex config.toml path is a directory, expected TOML file: {config_path}")
    if config_path.exists():
        try:
            existing_toml = config_path.read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"Could not read {config_path}: {exc}") from exc

    updated_toml = ensure_codex_config_toml(existing_toml)

    codex_dir.mkdir(parents=True, exist_ok=True)
    if existing_hooks_text is None or rendered_hooks != existing_hooks_text:
        atomic_write_text(hooks_path, rendered_hooks)
    if existing_toml is None or updated_toml != existing_toml:
        atomic_write_text(config_path, updated_toml)

    return [hooks_path, config_path]
