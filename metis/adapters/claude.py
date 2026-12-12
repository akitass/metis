"""Claude Code harness adapter (`.claude/settings.json` and event payload translation)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from metis._io import atomic_write_text
from metis.adapters import (
    NormalizedPreCompactEvent,
    NormalizedPreInvocationEvent,
    NormalizedSessionStartEvent,
    NormalizedStopEvent,
    clean_prompt_query,
    extract_stop_edit_hints,
    format_python_command_for_shell,
    normalize_windows_command_path,
    parse_pre_compact_payload,
    payload_session_id,
    payload_transcript_path,
)

CLAUDE_HOOK_MARKER = "metis hook"
# Required events: vaults set up before v0.8.0 must keep passing `metis doctor`.
CLAUDE_EXPECTED_EVENTS: tuple[str, ...] = ("SessionStart", "UserPromptSubmit", "Stop")
# Optional bonus events installed since v0.8.0; their absence is only an upgrade hint.
CLAUDE_OPTIONAL_EVENTS: tuple[str, ...] = ("PreCompact",)
CLAUDE_INSTALLED_EVENTS: tuple[str, ...] = (*CLAUDE_EXPECTED_EVENTS, *CLAUDE_OPTIONAL_EVENTS)


def _extract_candidates(payload: dict[str, Any]) -> tuple[str, ...]:
    if not isinstance(payload, dict):
        return ()
    cwd_val = payload.get("cwd")
    if isinstance(cwd_val, str) and cwd_val.strip():
        return (cwd_val,)
    return ()


class ClaudeAdapter:
    """Translates Claude Code lifecycle hooks (`SessionStart`, `UserPromptSubmit`, `PreCompact`, `Stop`)."""

    name = "claude"

    def parse_session_start(self, payload: dict[str, Any]) -> NormalizedSessionStartEvent:
        session_id = ""
        if isinstance(payload, dict):
            session_id = str(payload.get("session_id") or payload.get("conversationId") or "").strip()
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
        query = clean_prompt_query(
            payload.get("prompt") or payload.get("lastUserInput") or payload.get("query")
        )
        # Claude Code's `UserPromptSubmit` fires strictly once per user prompt submission.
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
        edited_files, has_edits, last_edit_at, transcript_path = extract_stop_edit_hints(payload)
        return NormalizedStopEvent(
            session_id=str(payload.get("session_id") or payload.get("conversationId") or "").strip(),
            summary=str(
                payload.get("last_assistant_message") or payload.get("lastUserInput") or ""
            ).strip(),
            reason=str(payload.get("terminationReason") or "").strip(),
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
        # Claude Code's `PreCompact` accepts no `additionalContext`: on exit 0 its plain
        # stdout becomes instructions for the compaction summary, so the reminder survives
        # into post-compaction context. JSON would be parsed as a hook decision instead.
        return reminder if reminder.strip() else ""


def build_claude_hooks_config(
    *,
    python_cmd: str | None = None,
    extra_args: str = "",
) -> dict[str, Any]:
    """Build the Metis `hooks` entries for `.claude/settings.json`.

    `extra_args` (e.g. bridge `--vault ... --project ... --bridged`) is appended to every command.
    Windows paths are written with forward slashes because Claude Code runs hooks in Git Bash.
    """
    py = format_python_command_for_shell(python_cmd)
    suffix = f" {extra_args.strip()}" if extra_args.strip() else ""

    def _entries(hook_command: str) -> list[dict[str, Any]]:
        command = normalize_windows_command_path(
            f"{py} -m metis hook {hook_command} --adapter claude{suffix}"
        )
        return [{"matcher": "", "hooks": [{"type": "command", "command": command}]}]

    return {
        "SessionStart": _entries("session-start"),
        "UserPromptSubmit": _entries("pre-invocation"),
        "PreCompact": _entries("pre-compact"),
        "Stop": _entries("stop"),
    }


def _is_metis_claude_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(
        isinstance(h, dict) and CLAUDE_HOOK_MARKER in str(h.get("command", ""))
        for h in hooks
    )


# Metis-generated commands always look like `<python> -m metis hook <event> --adapter ...`;
# the stricter match keeps user commands that merely mention "metis hook" (e.g. `echo`).
_METIS_HOOK_COMMAND_RE = re.compile(r"\bmetis hook [a-z][a-z_-]*\s+--adapter\b")


def _is_metis_claude_handler(handler: Any) -> bool:
    return isinstance(handler, dict) and bool(
        _METIS_HOOK_COMMAND_RE.search(str(handler.get("command", "")))
    )


def find_backslash_hook_commands(settings: dict[str, Any]) -> list[tuple[str, str]]:
    """Return `(event, command)` for Metis handlers whose Windows paths break in Git Bash."""
    hooks_section = settings.get("hooks")
    if not isinstance(hooks_section, dict):
        return []
    found: list[tuple[str, str]] = []
    for event_name, entries in hooks_section.items():
        for entry in entries if isinstance(entries, list) else []:
            handlers = entry.get("hooks") if isinstance(entry, dict) else None
            for handler in handlers if isinstance(handlers, list) else []:
                if not _is_metis_claude_handler(handler):
                    continue
                command = str(handler["command"])
                if normalize_windows_command_path(command) != command:
                    found.append((str(event_name), command))
    return found


def _strip_metis_claude_handlers(entry: Any) -> tuple[bool, Any]:
    """Return `(keep, cleaned)`: drop only Metis handlers, keeping user handlers in shared groups."""
    if not isinstance(entry, dict):
        return True, entry
    hooks = entry.get("hooks")
    if not isinstance(hooks, list) or not any(_is_metis_claude_handler(h) for h in hooks):
        return True, entry
    remaining = [h for h in hooks if not _is_metis_claude_handler(h)]
    if not remaining:
        return False, None
    cleaned = dict(entry)
    cleaned["hooks"] = remaining
    return True, cleaned


def merge_claude_settings_config(
    existing: dict[str, Any] | None,
    *,
    python_cmd: str | None = None,
    extra_args: str = "",
) -> dict[str, Any]:
    """Idempotently merge Metis hooks into an existing `.claude/settings.json` dict."""
    merged = dict(existing) if isinstance(existing, dict) else {}
    hooks_section = dict(merged.get("hooks")) if isinstance(merged.get("hooks"), dict) else {}
    new_hooks = build_claude_hooks_config(python_cmd=python_cmd, extra_args=extra_args)

    for event_name, desired_entries in new_hooks.items():
        current_list = hooks_section.get(event_name)
        preserved: list[Any] = []
        for item in current_list if isinstance(current_list, list) else []:
            keep, cleaned = _strip_metis_claude_handlers(item)
            if keep:
                preserved.append(cleaned)
        hooks_section[event_name] = [*preserved, *desired_entries]

    merged["hooks"] = hooks_section
    return merged


def install_claude_adapter(
    vault_root: Path,
    *,
    python_cmd: str | None = None,
) -> list[Path]:
    """Non-destructively install Metis hooks into `.claude/settings.json`."""
    root = Path(vault_root).expanduser().resolve()
    target = root / ".claude" / "settings.json"
    existing: dict[str, Any] = {}
    if target.is_file():
        try:
            parsed = json.loads(target.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                existing = parsed
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            existing = {}
    merged = merge_claude_settings_config(existing, python_cmd=python_cmd)
    atomic_write_text(target, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
    return [target]
