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
from collections.abc import Callable, Sequence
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
    """Return the active Python executable path (`sys.executable`) or OS fallback.

    Using `sys.executable` ensures isolated installs (`pipx`, `uv tool`, `venv`)
    embed an interpreter that can reliably `import metis` without requiring `--python`.
    """
    exe = (sys.executable or "").strip()
    if exe:
        return exe
    return "python" if sys.platform == "win32" else "python3"


def format_python_command_for_shell(python_cmd: str | None) -> str:
    """Normalize and double-quote a Python executable path when it contains spaces.

    Avoids `shlex.quote` single-quote quoting, which breaks Windows `cmd.exe`
    and most shell-based hook runners. Uses `subprocess.list2cmdline` / double
    quotes for spaced paths while preserving multi-token launchers like `py -3`,
    `/usr/bin/env python3`, or `"C:\\Program Files\\Python313\\python.exe" -u`.
    """
    cleaned = python_cmd.strip() if isinstance(python_cmd, str) else ""
    if not cleaned:
        cleaned = default_python_command().strip()
        if not cleaned:
            return "python" if sys.platform == "win32" else "python3"

    # Preserve commands that already start with a balanced double-quoted token
    # (either `"C:\Path With Spaces\python.exe"` or `"C:\Path With Spaces\python.exe" -u`).
    if cleaned[0] == '"':
        end_quote = cleaned.find('"', 1)
        if end_quote != -1 and (
            end_quote == len(cleaned) - 1 or cleaned[end_quote + 1].isspace()
        ):
            return cleaned

    # Unwrap POSIX single quotes around the leading token so Windows cmd.exe never sees `'...'`.
    if cleaned[0] == "'":
        end_quote = cleaned.find("'", 1)
        if end_quote != -1 and (
            end_quote == len(cleaned) - 1 or cleaned[end_quote + 1].isspace()
        ):
            inner = cleaned[1:end_quote]
            rest = cleaned[end_quote + 1 :].strip()
            formatted_head = (
                subprocess.list2cmdline([inner])
                if any(ch.isspace() for ch in inner)
                else inner
            )
            return f"{formatted_head} {rest}".strip()

    if any(ch.isspace() for ch in cleaned):
        is_single_exec = False
        try:
            is_single_exec = Path(cleaned).is_file() or bool(shutil.which(cleaned))
        except (OSError, ValueError):
            is_single_exec = False

        tokens = cleaned.split()
        first_token = tokens[0]
        trailing_tokens = tokens[1:]
        first_is_exec = False
        try:
            first_is_exec = bool(shutil.which(first_token)) or Path(first_token).is_file()
        except (OSError, ValueError):
            first_is_exec = False

        # An unquoted spaced single path (e.g. `C:\Program Files\Python313\python.exe`
        # or `/Users/Jane Doe/venv/bin/python`) has path separators continuing after spaces,
        # unlike multi-token launchers like `/usr/bin/env python3` or `./.venv/bin/python -u`.
        has_continued_path = any(
            ("\\" in tok or "/" in tok) and not tok.startswith("-")
            for tok in trailing_tokens
        )
        looks_like_spaced_path = (
            ("\\" in cleaned or "/" in cleaned)
            and not first_is_exec
            and has_continued_path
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


from metis.adapters.antigravity import (
    ANTIGRAVITY_EXPECTED_EVENTS,
    AntigravityAdapter,
    install_antigravity_adapter,
)
from metis.adapters.claude import (
    CLAUDE_EXPECTED_EVENTS,
    ClaudeAdapter,
    install_claude_adapter,
)
from metis.adapters.codex import (
    CODEX_EXPECTED_EVENTS,
    CodexAdapter,
    install_codex_adapter,
)
from metis.adapters.hermes import (
    HERMES_EXPECTED_EVENTS,
    HermesAdapter,
    install_hermes_adapter,
)
from metis.adapters.plain import PlainAdapter


@dataclass(frozen=True)
class AdapterInstallSpec:
    """Registry descriptor for an installable harness adapter."""

    name: str
    events: tuple[str, ...]
    installer: Callable[..., list[Path]]


_ADAPTERS: dict[str, HookAdapter] = {
    "antigravity": AntigravityAdapter(),
    "claude": ClaudeAdapter(),
    "codex": CodexAdapter(),
    "hermes": HermesAdapter(),
    "plain": PlainAdapter(),
}

_INSTALL_SPECS: dict[str, AdapterInstallSpec] = {
    "antigravity": AdapterInstallSpec(
        name="antigravity",
        events=ANTIGRAVITY_EXPECTED_EVENTS,
        installer=install_antigravity_adapter,
    ),
    "claude": AdapterInstallSpec(
        name="claude",
        events=CLAUDE_EXPECTED_EVENTS,
        installer=install_claude_adapter,
    ),
    "codex": AdapterInstallSpec(
        name="codex",
        events=CODEX_EXPECTED_EVENTS,
        installer=install_codex_adapter,
    ),
    "hermes": AdapterInstallSpec(
        name="hermes",
        events=HERMES_EXPECTED_EVENTS,
        installer=install_hermes_adapter,
    ),
}

HOOK_ADAPTERS: tuple[str, ...] = tuple(_ADAPTERS.keys())
INSTALLABLE_ADAPTERS: tuple[str, ...] = tuple(_INSTALL_SPECS.keys())


def get_adapter(name: str) -> HookAdapter:
    """Look up a registered harness adapter (falls back to `PlainAdapter`)."""
    return _ADAPTERS.get(name, _ADAPTERS["plain"])


def get_adapter_events(name: str) -> list[str]:
    """Return the configured lifecycle event names for an installable adapter."""
    spec = _INSTALL_SPECS.get(name)
    if spec is None:
        raise ValueError(f"Unsupported hook adapter: {name!r}")
    return list(spec.events)


def install_adapter_config(
    name: str,
    vault_root: Path,
    *,
    python_cmd: str | None = None,
) -> list[Path]:
    """Dispatch non-destructive vault installation to a registered harness adapter."""
    spec = _INSTALL_SPECS.get(name)
    if spec is None:
        raise ValueError(f"Unsupported hook adapter: {name!r}")
    return spec.installer(vault_root, python_cmd=python_cmd)


def resolve_install_adapters(
    raw_adapters: Sequence[str],
    *,
    allow_none: bool = False,
) -> tuple[str, ...]:
    """Expand CLI adapter selections (`all`, `none`, or explicit adapter names)."""
    if allow_none and "none" in raw_adapters:
        return ()
    if "all" in raw_adapters:
        return INSTALLABLE_ADAPTERS
    resolved: list[str] = []
    for name in raw_adapters:
        if name not in _INSTALL_SPECS:
            raise ValueError(f"Unsupported hook adapter: {name!r}")
        if name not in resolved:
            resolved.append(name)
    return tuple(resolved)


__all__ = [
    "AdapterInstallSpec",
    "AntigravityAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "HOOK_ADAPTERS",
    "HermesAdapter",
    "HookAdapter",
    "INSTALLABLE_ADAPTERS",
    "NormalizedPreInvocationEvent",
    "NormalizedSessionStartEvent",
    "NormalizedStopEvent",
    "PlainAdapter",
    "clean_prompt_query",
    "default_python_command",
    "format_python_command_for_shell",
    "get_adapter",
    "get_adapter_events",
    "install_adapter_config",
    "resolve_install_adapters",
]
