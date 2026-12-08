"""Generic plain JSON adapter for scripting and custom harnesses."""

from __future__ import annotations

from typing import Any

from metis.adapters import (
    NormalizedPreInvocationEvent,
    NormalizedSessionStartEvent,
    NormalizedStopEvent,
    clean_prompt_query,
    extract_stop_edit_hints,
)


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


class PlainAdapter:
    """Harness-neutral adapter returning `{"context": ...}` for scripting/custom runners."""

    name = "plain"

    def parse_session_start(self, payload: dict[str, Any]) -> NormalizedSessionStartEvent:
        session_id = ""
        if isinstance(payload, dict):
            session_id = str(payload.get("session_id") or payload.get("conversationId") or "").strip()
        return NormalizedSessionStartEvent(
            vault_candidates=_extract_candidates(payload),
            session_id=session_id,
        )

    def format_session_start(self, context: str) -> dict[str, Any]:
        return {"context": context} if context.strip() else {}

    def parse_pre_invocation(self, payload: dict[str, Any]) -> NormalizedPreInvocationEvent:
        if not isinstance(payload, dict):
            return NormalizedPreInvocationEvent()
        query = clean_prompt_query(
            payload.get("query") or payload.get("prompt") or payload.get("lastUserInput")
        )
        raw_first = payload.get("is_first_turn")
        is_first = True if raw_first is None else bool(raw_first)
        return NormalizedPreInvocationEvent(
            query=query,
            is_first_turn=is_first,
            vault_candidates=_extract_candidates(payload),
        )

    def format_pre_invocation(self, context: str) -> dict[str, Any]:
        return {"context": context} if context.strip() else {}

    def parse_stop(self, payload: dict[str, Any]) -> NormalizedStopEvent:
        if not isinstance(payload, dict):
            return NormalizedStopEvent()
        edited_files, has_edits, last_edit_at, transcript_path = extract_stop_edit_hints(payload)
        return NormalizedStopEvent(
            session_id=str(payload.get("session_id") or payload.get("conversationId") or "").strip(),
            summary=str(
                payload.get("summary")
                or payload.get("lastUserInput")
                or payload.get("last_assistant_message")
                or ""
            ).strip(),
            reason=str(payload.get("reason") or payload.get("terminationReason") or "").strip(),
            is_continuation=bool(
                payload.get("is_continuation")
                or payload.get("continuationActive")
                or payload.get("stop_hook_active")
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
