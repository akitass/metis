"""Thin, harness-specific hook adapters for Metis.

Translates client-specific hook payloads (e.g. Antigravity's `invocationNum`,
`lastUserInput`, `continuationActive`; Claude Code's `prompt`, `stop_hook_active`)
into harness-agnostic normalized events for the Metis core engine, and formats
core outputs back into each harness's expected JSON contract.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class NormalizedSessionStartEvent:
    """Harness-agnostic `SessionStart` input."""

    vault_candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class NormalizedPreInvocationEvent:
    """Harness-agnostic per-turn prompt retrieval input."""

    query: str = ""
    is_first_turn: bool = True
    vault_candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class NormalizedStopEvent:
    """Harness-agnostic session-stop trace input."""

    session_id: str = ""
    summary: str = ""
    reason: str = ""
    is_continuation: bool = False
    vault_candidates: tuple[str, ...] = ()


class HookAdapter(Protocol):
    """Protocol implemented by every thin harness adapter."""

    name: str

    def parse_session_start(self, payload: dict[str, Any]) -> NormalizedSessionStartEvent: ...

    def format_session_start(self, context: str) -> dict[str, Any]: ...

    def parse_pre_invocation(self, payload: dict[str, Any]) -> NormalizedPreInvocationEvent: ...

    def format_pre_invocation(self, context: str) -> dict[str, Any]: ...

    def parse_stop(self, payload: dict[str, Any]) -> NormalizedStopEvent: ...


def default_python_command() -> str:
    """Return the conventional Python launcher name for the current OS."""
    return "python" if sys.platform == "win32" else "python3"


def format_python_command_for_shell(python_cmd: str | None) -> str:
    """Normalize and double-quote a Python executable path when it contains spaces.

    Avoids `shlex.quote` single-quote quoting, which breaks Windows `cmd.exe`
    and most shell-based hook runners. Uses `subprocess.list2cmdline` / double
    quotes for spaced paths while preserving multi-token launchers like `py -3`.
    """
    cleaned = python_cmd.strip() if isinstance(python_cmd, str) else ""
    if not cleaned:
        return default_python_command()

    # If already wrapped in double quotes, preserve cleanly.
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        return cleaned

    # Unwrap POSIX single quotes around a spaced path so Windows cmd.exe never sees `'...'`.
    if len(cleaned) >= 2 and cleaned[0] == "'" and cleaned[-1] == "'":
        inner = cleaned[1:-1]
        if any(ch.isspace() for ch in inner):
            cleaned = inner
        else:
            return inner

    if any(ch.isspace() for ch in cleaned):
        is_single_exec = False
        try:
            is_single_exec = Path(cleaned).is_file() or bool(shutil.which(cleaned))
        except (OSError, ValueError):
            is_single_exec = False

        first_token = cleaned.split()[0]
        looks_like_spaced_path = (
            ("\\" in cleaned or "/" in cleaned)
            and not shutil.which(first_token)
            and not Path(first_token).is_file()
        )
        if is_single_exec or looks_like_spaced_path:
            return subprocess.list2cmdline([cleaned])

    return cleaned


def clean_prompt_query(raw: Any) -> str:
    """Return a usable stripped query string or `""` if empty / too short."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if len(cleaned) < 2:
        return ""
    return cleaned


from metis.adapters.antigravity import AntigravityAdapter
from metis.adapters.claude import ClaudeAdapter
from metis.adapters.plain import PlainAdapter

_ADAPTERS: dict[str, HookAdapter] = {
    "antigravity": AntigravityAdapter(),
    "claude": ClaudeAdapter(),
    "plain": PlainAdapter(),
}


def get_adapter(name: str) -> HookAdapter:
    """Look up a registered harness adapter (falls back to `PlainAdapter`)."""
    return _ADAPTERS.get(name, _ADAPTERS["plain"])


__all__ = [
    "AntigravityAdapter",
    "ClaudeAdapter",
    "HookAdapter",
    "NormalizedPreInvocationEvent",
    "NormalizedSessionStartEvent",
    "NormalizedStopEvent",
    "PlainAdapter",
    "clean_prompt_query",
    "default_python_command",
    "format_python_command_for_shell",
    "get_adapter",
]
