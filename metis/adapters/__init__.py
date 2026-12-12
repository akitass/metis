"""Thin, harness-specific hook adapters for Metis.

Translates client-specific hook payloads (e.g. Antigravity's `invocationNum`,
`lastUserInput`, `continuationActive`; Claude Code's `prompt`, `stop_hook_active`)
into harness-agnostic normalized events for the Metis core engine, and formats
core outputs back into each harness's expected JSON contract.
"""

from __future__ import annotations

import json
import re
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
    session_id: str = ""
    transcript_path: str = ""


@dataclass(frozen=True)
class NormalizedPreInvocationEvent:
    """Harness-agnostic per-turn prompt retrieval input."""

    query: str = ""
    is_first_turn: bool = True
    vault_candidates: tuple[str, ...] = ()
    session_id: str = ""
    transcript_path: str = ""


@dataclass(frozen=True)
class NormalizedPreCompactEvent:
    """Harness-agnostic pre-compaction input (`PreCompact`)."""

    session_id: str = ""
    trigger: str = ""
    custom_instructions: str = ""
    vault_candidates: tuple[str, ...] = ()
    transcript_path: str = ""


@dataclass(frozen=True)
class NormalizedStopEvent:
    """Harness-agnostic session-stop trace input."""

    session_id: str = ""
    summary: str = ""
    reason: str = ""
    is_continuation: bool = False
    vault_candidates: tuple[str, ...] = ()
    edited_files: tuple[str, ...] = ()
    has_edits: bool = False
    last_edit_at: str = ""
    transcript_path: str = ""


class HookAdapter(Protocol):
    """Protocol implemented by every thin harness adapter."""

    name: str

    def parse_session_start(self, payload: dict[str, Any]) -> NormalizedSessionStartEvent: ...

    def format_session_start(self, context: str) -> dict[str, Any]: ...

    def parse_pre_invocation(self, payload: dict[str, Any]) -> NormalizedPreInvocationEvent: ...

    def format_pre_invocation(self, context: str) -> dict[str, Any]: ...

    def parse_stop(self, payload: dict[str, Any]) -> NormalizedStopEvent: ...

    def format_stop_block(self, reason: str) -> dict[str, Any]: ...

    def parse_pre_compact(self, payload: dict[str, Any]) -> NormalizedPreCompactEvent: ...

    def format_pre_compact(self, reminder: str) -> dict[str, Any] | str: ...


_META_CONTROL_RE = re.compile(r"[\r\n\t`]+")


def payload_meta(payload: Any, keys: Sequence[str]) -> str:
    """Return the first non-empty single-line string value among `keys` in a raw payload."""
    if not isinstance(payload, dict):
        return ""
    for key in keys:
        val = payload.get(key)
        if isinstance(val, str):
            cleaned = _META_CONTROL_RE.sub(" ", val).strip()
            if cleaned:
                return cleaned
    return ""


def payload_session_id(payload: Any) -> str:
    """Extract a harness session identifier (`session_id`, `conversationId`, or `chat_id`)."""
    return payload_meta(payload, ("session_id", "conversationId", "chat_id"))


def payload_transcript_path(payload: Any) -> str:
    """Extract an optional harness transcript path (`transcript_path`)."""
    return payload_meta(payload, ("transcript_path", "transcriptPath"))


def parse_pre_compact_payload(
    payload: Any,
    vault_candidates: tuple[str, ...],
) -> NormalizedPreCompactEvent:
    """Shared `PreCompact` payload normalization (the field set is identical across harnesses)."""
    if not isinstance(payload, dict):
        return NormalizedPreCompactEvent()
    raw_custom = payload.get("custom_instructions")
    return NormalizedPreCompactEvent(
        session_id=payload_session_id(payload),
        trigger=payload_meta(payload, ("trigger", "compaction_trigger", "reason")).lower(),
        custom_instructions=raw_custom.strip() if isinstance(raw_custom, str) else "",
        vault_candidates=vault_candidates,
        transcript_path=payload_transcript_path(payload),
    )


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


# `-P` (Python 3.11+) keeps the working directory off `sys.path`. Hooks run with cwd set to
# the user's project, where a local `metis/` or `json.py` would otherwise shadow the real module.
METIS_MODULE_ARGS = "-P -m metis"


def metis_module_command(python_cmd: str | None) -> str:
    """Return the shell-ready `<python> -P -m metis` prefix for generated commands."""
    py = format_python_command_for_shell(python_cmd)
    return f"{py.removesuffix(' -P').rstrip()} {METIS_MODULE_ARGS}"


# `C:\dir` or `\\server\share`; a lone `\` may be a legitimate POSIX escape (`My\ Dir`).
_WINDOWS_BACKSLASH_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\|(?<![^\s\"'])\\\\[^\\\s]")


def normalize_windows_command_path(command: str) -> str:
    """Return `command` with forward-slash paths when it carries Windows backslash paths.

    Claude Code on Windows runs hook commands in Git Bash, where unquoted backslashes are
    eaten (`C:\\Py\\python.exe` -> `C:Pypython.exe`). Forward slashes run unchanged under
    Git Bash, cmd.exe, and PowerShell.
    """
    if sys.platform == "win32" or _WINDOWS_BACKSLASH_PATH_RE.search(command):
        return command.replace("\\", "/")
    return command


def clean_prompt_query(raw: Any) -> str:
    """Return a usable stripped query string or `""` if empty / too short."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if len(cleaned) < 2:
        return ""
    return cleaned


_WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "edit",
        "write",
        "multiedit",
        "notebookedit",
        "edit_file",
        "write_file",
        "write_to_file",
        "create_file",
        "save_file",
        "patch_file",
        "apply_patch",
        "replace_file_content",
        "multi_replace_file_content",
        "str_replace_editor",
        "str_replace_based_edit_tool",
        "file_edit",
        "file_write",
    }
)


def _is_write_tool_name(name: Any) -> bool:
    if not isinstance(name, str) or not name.strip():
        return False
    lowered = name.strip().lower()
    if lowered in _WRITE_TOOL_NAMES:
        return True
    base = lowered.rsplit(".", 1)[-1].rsplit("/", 1)[-1]
    return base in _WRITE_TOOL_NAMES


def _extract_paths_from_tool_obj(obj: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    sources: list[dict[str, Any]] = []
    queue: list[dict[str, Any]] = [obj]
    seen: set[int] = set()
    while queue:
        cur = queue.pop(0)
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        sources.append(cur)
        for nested_key in ("input", "arguments", "args", "params", "parameters", "function"):
            nested = cur.get(nested_key)
            if isinstance(nested, dict):
                queue.append(nested)
            elif isinstance(nested, str):
                stripped = nested.strip()
                if stripped.startswith("{") and stripped.endswith("}"):
                    try:
                        parsed = json.loads(stripped)
                    except (json.JSONDecodeError, ValueError):
                        parsed = None
                    if isinstance(parsed, dict):
                        queue.append(parsed)
    for src in sources:
        for path_key in (
            "file_path",
            "filepath",
            "path",
            "TargetFile",
            "target_file",
            "targetFile",
            "AbsolutePath",
            "DirectoryPath",
            "SearchPath",
            "SearchDirectory",
            "notebook_path",
            "Path",
            "filename",
        ):
            val = src.get(path_key)
            if isinstance(val, str) and val.strip() and val.strip() not in paths:
                paths.append(val.strip())
    return paths


def extract_stop_edit_hints(payload: dict[str, Any]) -> tuple[tuple[str, ...], bool, str, str]:
    """Extract `(edited_files, has_edits, last_edit_at, transcript_path)` from a raw Stop payload."""
    if not isinstance(payload, dict):
        return (), False, "", ""

    edited_files: list[str] = []
    has_edits = False
    last_edit_at = ""

    for bool_key in ("has_edits", "edited", "files_modified", "vault_edited"):
        if payload.get(bool_key) is True:
            has_edits = True

    for ts_key in ("last_edit_at", "edited_at"):
        val = payload.get(ts_key)
        if isinstance(val, str) and val.strip():
            last_edit_at = val.strip()
            break

    for list_key in ("edited_files", "modified_files", "changed_files", "files_edited", "vault_edits"):
        raw = payload.get(list_key)
        if isinstance(raw, str) and raw.strip():
            if raw.strip() not in edited_files:
                edited_files.append(raw.strip())
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item.strip() and item.strip() not in edited_files:
                    edited_files.append(item.strip())

    for tools_key in ("tool_calls", "tools_used", "tool_uses"):
        raw_tools = payload.get(tools_key)
        if not isinstance(raw_tools, list):
            continue
        for entry in raw_tools:
            if isinstance(entry, str):
                if _is_write_tool_name(entry):
                    has_edits = True
                continue
            if not isinstance(entry, dict):
                continue
            tool_name = entry.get("name") or entry.get("tool") or entry.get("tool_name") or ""
            if not _is_write_tool_name(tool_name):
                continue
            has_edits = True
            for p in _extract_paths_from_tool_obj(entry):
                if p not in edited_files:
                    edited_files.append(p)
            ts_val = entry.get("timestamp") or entry.get("at")
            if isinstance(ts_val, str) and ts_val.strip():
                last_edit_at = ts_val.strip()

    if edited_files:
        has_edits = True

    raw_transcript = payload.get("transcript_path")
    transcript_path = raw_transcript.strip() if isinstance(raw_transcript, str) and raw_transcript.strip() else ""
    return tuple(edited_files), has_edits, last_edit_at, transcript_path


from metis.adapters.antigravity import (
    ANTIGRAVITY_EXPECTED_EVENTS,
    AntigravityAdapter,
    install_antigravity_adapter,
)
from metis.adapters.claude import (
    CLAUDE_INSTALLED_EVENTS,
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
}

_INSTALL_SPECS: dict[str, AdapterInstallSpec] = {
    "antigravity": AdapterInstallSpec(
        name="antigravity",
        events=ANTIGRAVITY_EXPECTED_EVENTS,
        installer=install_antigravity_adapter,
    ),
    "claude": AdapterInstallSpec(
        name="claude",
        events=CLAUDE_INSTALLED_EVENTS,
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
    """Look up a registered harness adapter."""
    adapter = _ADAPTERS.get(name)
    if adapter is None:
        raise ValueError(f"Unsupported hook adapter: {name!r}")
    return adapter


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
    "NormalizedPreCompactEvent",
    "NormalizedPreInvocationEvent",
    "NormalizedSessionStartEvent",
    "NormalizedStopEvent",
    "clean_prompt_query",
    "default_python_command",
    "extract_stop_edit_hints",
    "format_python_command_for_shell",
    "get_adapter",
    "get_adapter_events",
    "install_adapter_config",
    "normalize_windows_command_path",
    "parse_pre_compact_payload",
    "payload_meta",
    "payload_session_id",
    "payload_transcript_path",
    "resolve_install_adapters",
]
