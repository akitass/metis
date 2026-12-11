"""Antigravity harness adapter (`.agents/hooks.json` and event payload translation)."""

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
    parse_pre_compact_payload,
    payload_session_id,
    payload_transcript_path,
    extract_stop_edit_hints,
    format_python_command_for_shell,
)

ANTIGRAVITY_HOOK_KEY = "metis-memory"
HOOK_COMMAND_MARKER = "metis hook"
ANTIGRAVITY_EXPECTED_EVENTS: tuple[str, ...] = ("SessionStart", "PreInvocation", "Stop")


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
            if isinstance(item, str) and item.strip():
                out.append(item)
    return tuple(out)


def _is_first_turn_from_invocation_num(payload: dict[str, Any]) -> bool:
    """Translate Antigravity's `invocationNum` into harness-agnostic `is_first_turn`."""
    if not isinstance(payload, dict):
        return True
    raw = payload.get("invocationNum")
    if raw is None or isinstance(raw, bool):
        return True
    if isinstance(raw, (int, float)):
        return raw <= 0
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return True
        try:
            return float(stripped) <= 0
        except ValueError:
            return True
    return True


class AntigravityAdapter:
    """Translates Antigravity lifecycle hooks to and from Metis normalized events."""

    name = "antigravity"

    def parse_session_start(self, payload: dict[str, Any]) -> NormalizedSessionStartEvent:
        session_id = ""
        if isinstance(payload, dict):
            session_id = str(payload.get("conversationId") or payload.get("session_id") or "").strip()
        return NormalizedSessionStartEvent(
            vault_candidates=_extract_candidates(payload),
            session_id=session_id,
            transcript_path=payload_transcript_path(payload),
        )

    def format_session_start(self, context: str) -> dict[str, Any]:
        if not context.strip():
            return {}
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": context,
                    }
                }
            ]
        }

    def parse_pre_invocation(self, payload: dict[str, Any]) -> NormalizedPreInvocationEvent:
        if not isinstance(payload, dict):
            return NormalizedPreInvocationEvent()
        query = clean_prompt_query(
            payload.get("lastUserInput") or payload.get("query") or payload.get("prompt")
        )
        return NormalizedPreInvocationEvent(
            query=query,
            is_first_turn=_is_first_turn_from_invocation_num(payload),
            vault_candidates=_extract_candidates(payload),
            session_id=payload_session_id(payload),
            transcript_path=payload_transcript_path(payload),
        )

    def format_pre_invocation(self, context: str) -> dict[str, Any]:
        if not context.strip():
            return {}
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": context,
                    }
                }
            ],
            "terminationBehavior": "",
        }

    def parse_stop(self, payload: dict[str, Any]) -> NormalizedStopEvent:
        if not isinstance(payload, dict):
            return NormalizedStopEvent()
        edited_files, has_edits, last_edit_at, transcript_path = extract_stop_edit_hints(payload)
        return NormalizedStopEvent(
            session_id=str(payload.get("conversationId") or payload.get("session_id") or "").strip(),
            summary=str(
                payload.get("lastUserInput") or payload.get("last_assistant_message") or ""
            ).strip(),
            reason=str(payload.get("terminationReason") or "").strip(),
            is_continuation=(
                payload.get("continuationActive") is True
                or payload.get("stop_hook_active") is True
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
            "decision": "continue",
            "reason": reason,
        }

    def parse_pre_compact(self, payload: dict[str, Any]) -> NormalizedPreCompactEvent:
        return parse_pre_compact_payload(payload, _extract_candidates(payload))

    def format_pre_compact(self, reminder: str) -> dict[str, Any]:
        # Antigravity exposes no compaction event; reuse its non-blocking system-message step.
        return self.format_session_start(reminder)


def build_antigravity_hooks_config(
    *,
    python_cmd: str | None = None,
    timeout: int = 10,
    extra_args: str = "",
) -> dict[str, Any]:
    """Build the Metis entry for `.agents/hooks.json` (`extra_args` is appended to every command)."""
    py = format_python_command_for_shell(python_cmd)
    extra_args = f" {extra_args.strip()}" if extra_args.strip() else ""
    return {
        ANTIGRAVITY_HOOK_KEY: {
            "SessionStart": [
                {
                    "type": "command",
                    "command": f"{py} -m metis hook session-start --adapter antigravity{extra_args}",
                    "timeout": timeout,
                }
            ],
            "PreInvocation": [
                {
                    "type": "command",
                    "command": f"{py} -m metis hook pre-invocation --adapter antigravity{extra_args}",
                    "timeout": timeout,
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": f"{py} -m metis hook stop --adapter antigravity{extra_args}",
                    "timeout": timeout,
                }
            ],
        }
    }


def _is_metis_antigravity_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    return HOOK_COMMAND_MARKER in str(entry.get("command", ""))


# Stricter than the doctor marker: user commands that merely mention "metis hook" survive merges.
_METIS_HOOK_COMMAND_RE = re.compile(r"\bmetis hook [a-z][a-z_-]*\s+--adapter\b")


def _is_generated_metis_antigravity_entry(entry: Any) -> bool:
    return isinstance(entry, dict) and bool(
        _METIS_HOOK_COMMAND_RE.search(str(entry.get("command", "")))
    )


def merge_antigravity_hooks_config(
    existing: dict[str, Any] | None,
    *,
    python_cmd: str | None = None,
    timeout: int = 10,
    extra_args: str = "",
) -> dict[str, Any]:
    """Idempotently merge Metis hooks into an existing `.agents/hooks.json` dict."""
    merged = dict(existing) if isinstance(existing, dict) else {}
    desired_group = build_antigravity_hooks_config(
        python_cmd=python_cmd, timeout=timeout, extra_args=extra_args
    )[
        ANTIGRAVITY_HOOK_KEY
    ]
    existing_group = (
        dict(merged.get(ANTIGRAVITY_HOOK_KEY))
        if isinstance(merged.get(ANTIGRAVITY_HOOK_KEY), dict)
        else {}
    )

    for event_name, desired_entries in desired_group.items():
        current_list = existing_group.get(event_name)
        preserved = [
            item
            for item in (current_list if isinstance(current_list, list) else [])
            if not _is_generated_metis_antigravity_entry(item)
        ]
        existing_group[event_name] = [*preserved, *desired_entries]

    merged[ANTIGRAVITY_HOOK_KEY] = existing_group
    return merged


def install_antigravity_adapter(
    vault_root: Path,
    *,
    python_cmd: str | None = None,
) -> list[Path]:
    """Non-destructively install Metis hooks into `.agents/hooks.json`."""
    root = Path(vault_root).expanduser().resolve()
    target = root / ".agents" / "hooks.json"
    existing: dict[str, Any] = {}
    if target.is_file():
        try:
            parsed = json.loads(target.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                existing = parsed
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            existing = {}
    merged = merge_antigravity_hooks_config(existing, python_cmd=python_cmd)
    atomic_write_text(target, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
    return [target]
