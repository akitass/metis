"""Harness-agnostic lifecycle hook core for Metis (Python 3 stdlib).

Client-specific payload parsing, output formatting, and hook config schemas live
under `metis/adapters/` (`antigravity.py`, `claude.py`, `plain.py`). This module
owns only the core vault logic operating on normalized events:
- `SessionStart`: privacy-safe hot-context assembly
- `PreInvocation`: token-budgeted SQLite FTS5 context injection
- `Stop`: deterministic, append-only per-device `stream/` tracing
- `install_hooks` & `setup_vault_hooks`: non-destructive harness installation
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from metis.adapters import (
    NormalizedStopEvent,
    default_python_command,
    format_python_command_for_shell,
    get_adapter,
)
from metis.adapters.antigravity import (
    ANTIGRAVITY_HOOK_KEY,
    build_antigravity_hooks_config,
    merge_antigravity_hooks_config,
)
from metis.adapters.claude import (
    CLAUDE_HOOK_MARKER,
    build_claude_hooks_config,
    merge_claude_settings_config,
)
from metis.config import VaultConfig, find_vault_root
from metis.frontmatter import parse_frontmatter
from metis.lint import _count_pending_proposals
from metis.privacy import PrivacyGuard
from metis.search import estimate_tokens, index_vault, search_vault, truncate_to_tokens

DEVICE_ID_ENV_VAR = "METIS_DEVICE_ID"
PRE_INVOCATION_HEADER = "# Metis Relevant Context"
DEFAULT_PRE_INVOCATION_LIMIT = 5

_DEVICE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_WHITESPACE_RE = re.compile(r"\s+")


def get_device_slug() -> str:
    """Return a sanitized lowercase device identifier for conflict-free stream files."""
    raw = os.environ.get(DEVICE_ID_ENV_VAR) or socket.gethostname() or "local"
    slug = _DEVICE_SLUG_RE.sub("-", raw.strip()).strip("-").lower()
    return slug[:32] or "local"


def resolve_vault_root_from_candidates(
    candidates: tuple[str, ...],
    *,
    explicit_vault: str | Path | None = None,
) -> Path | None:
    """Locate the vault root from explicit path, normalized candidates, or cwd."""
    if explicit_vault is not None:
        return Path(explicit_vault).expanduser().resolve()

    search_paths: list[Path] = [Path(c) for c in candidates if c.strip()]
    search_paths.append(Path.cwd())

    for candidate in search_paths:
        try:
            found = find_vault_root(candidate)
        except (OSError, ValueError):
            continue
        if found is not None:
            return found
    return None


def resolve_vault_from_hook_payload(
    payload: dict[str, Any],
    *,
    explicit_vault: str | Path | None = None,
    adapter: str = "plain",
) -> Path | None:
    """Locate the vault root from a raw hook payload via its harness adapter."""
    event = get_adapter(adapter).parse_session_start(payload)
    return resolve_vault_root_from_candidates(
        event.vault_candidates,
        explicit_vault=explicit_vault,
    )


def _read_mind_body(guard: PrivacyGuard, path: Path) -> str:
    if not path.is_file():
        return ""
    text = guard.read_public_text(path)
    if text is None:
        return ""
    return parse_frontmatter(text).body.strip()


def build_session_context(
    config: VaultConfig,
    *,
    max_tokens: int | None = None,
    now: datetime | None = None,
) -> str:
    """Build a compact, privacy-safe hot-context packet for `SessionStart`."""
    budget = max_tokens if max_tokens is not None else config.retrieval.max_tokens
    if budget <= 0:
        return ""

    guard = PrivacyGuard(config)

    inbox_count = (
        sum(1 for _ in guard.iter_public_markdown(config.inbox_dir))
        if config.inbox_dir.is_dir()
        else 0
    )
    proposals_count = len(_count_pending_proposals(guard))
    ts = now if now is not None else datetime.now(timezone.utc).astimezone()
    current_time = ts.strftime("%Y-%m-%d %H:%M %Z").strip()

    header_lines = [
        f"# Metis Session Context — {config.vault_name}",
        f"- Current time: {current_time}",
    ]
    if config.assistant_name:
        header_lines.append(f"- Assistant: {config.assistant_name}")
    header_lines.extend(
        [
            f"- Note language: {config.language}",
            f"- Pending queue: {inbox_count} inbox note(s), {proposals_count} proposal(s) awaiting approval",
        ]
    )
    header = "\n".join(header_lines)
    used = estimate_tokens(header)
    if used >= budget:
        trimmed, _ = truncate_to_tokens(header, budget)
        return trimmed

    # Order prioritizes immediate continuity (`state`), distilled facts (`memory`), then `profile`.
    sections_spec = (
        ("Active State", config.state_file, 0.35),
        ("Long-Term Memory", config.memory_file, 0.40),
        ("User Profile", config.profile_file, 0.25),
    )

    remaining = budget - used
    rendered_parts = [header]

    # Collect non-empty sections first so unused share is redistributed cleanly.
    loaded: list[tuple[str, str, float]] = []
    for title, file_path, weight in sections_spec:
        body = _read_mind_body(guard, file_path)
        if body:
            loaded.append((title, body, weight))

    total_weight = sum(w for _, _, w in loaded) or 1.0
    for idx, (title, body, weight) in enumerate(loaded):
        if remaining <= 12:
            break
        section_heading = f"\n\n## {title}\n"
        heading_cost = estimate_tokens(section_heading)
        if remaining <= heading_cost + 4:
            break

        if idx == len(loaded) - 1:
            alloc = remaining - heading_cost
        else:
            share = max(20, int((budget - used) * (weight / total_weight)))
            alloc = min(remaining - heading_cost, share)

        fitted_body, _ = truncate_to_tokens(body, alloc)
        if not fitted_body.strip():
            continue

        block = f"{section_heading}{fitted_body}"
        block_cost = estimate_tokens(block)
        rendered_parts.append(block)
        remaining = max(0, remaining - block_cost)

    return "".join(rendered_parts).strip()


def format_session_start_output(context: str, *, adapter: str) -> dict[str, Any]:
    """Wrap hot context into the adapter-specific JSON stdout contract."""
    return get_adapter(adapter).format_session_start(context)


def _format_hit_within_budget(
    existing_lines: list[str],
    path: str,
    title: str,
    snippet: str,
    budget: int,
) -> str | None:
    """Format a single hit bullet while keeping total rendered tokens <= `budget`."""
    clean_title = _WHITESPACE_RE.sub(" ", title).strip() or Path(path).stem
    clean_snippet = _WHITESPACE_RE.sub(" ", snippet).strip()
    prefix = f"- [{path}] {clean_title}"

    if not clean_snippet:
        rendered = "\n".join([*existing_lines, prefix])
        return prefix if estimate_tokens(rendered) <= budget else None

    full_line = f"{prefix}: {clean_snippet}"
    if estimate_tokens("\n".join([*existing_lines, full_line])) <= budget:
        return full_line

    base_rendered = "\n".join([*existing_lines, f"{prefix}: "])
    avail = budget - estimate_tokens(base_rendered)
    if avail > 0:
        trimmed_snippet, _ = truncate_to_tokens(clean_snippet, avail)
        while trimmed_snippet:
            candidate_line = f"{prefix}: {trimmed_snippet}"
            if estimate_tokens("\n".join([*existing_lines, candidate_line])) <= budget:
                return candidate_line
            avail -= 1
            if avail <= 0:
                break
            trimmed_snippet, _ = truncate_to_tokens(clean_snippet, avail)

    if len(existing_lines) <= 1:
        bare_rendered = "\n".join([*existing_lines, prefix])
        if estimate_tokens(bare_rendered) <= budget:
            return prefix
    return None


def build_pre_invocation_context(
    config: VaultConfig,
    query: str,
    *,
    max_tokens: int | None = None,
    limit: int = DEFAULT_PRE_INVOCATION_LIMIT,
    auto_sync: bool = True,
) -> str:
    """Build compact, privacy-safe FTS5 context for per-turn prompt injection."""
    if max_tokens is None:
        budget = min(
            config.retrieval.pre_invocation_max_tokens,
            config.retrieval.max_tokens,
        )
    else:
        budget = max_tokens

    if budget <= 0 or limit <= 0 or not isinstance(query, str) or not query.strip():
        return ""

    header_cost = estimate_tokens(PRE_INVOCATION_HEADER)
    remaining = budget - header_cost
    if remaining <= 0:
        return ""

    response = search_vault(
        config,
        query,
        max_tokens=remaining,
        limit=limit,
        auto_sync=auto_sync,
    )
    if not response.hits:
        return ""

    guard = PrivacyGuard(config)
    lines = [PRE_INVOCATION_HEADER]
    for hit in response.hits:
        # Defense-in-depth: verify every hit against PrivacyGuard before formatting.
        if guard.is_private_file(config.vault_root / hit.path):
            continue
        bullet = _format_hit_within_budget(
            lines,
            hit.path,
            hit.title,
            hit.snippet,
            budget,
        )
        if bullet is None:
            if len(lines) > 1:
                break
            continue
        lines.append(bullet)

    if len(lines) <= 1:
        return ""
    return "\n".join(lines)


def format_pre_invocation_output(context: str, *, adapter: str) -> dict[str, Any]:
    """Wrap FTS5 turn context into the adapter-specific JSON stdout contract."""
    return get_adapter(adapter).format_pre_invocation(context)


def _clean_single_line(text: str, *, max_chars: int = 240) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", text).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def record_stop_event(
    config: VaultConfig,
    event: NormalizedStopEvent,
    *,
    adapter_label: str = "generic",
    now: datetime | None = None,
    device_slug: str | None = None,
) -> Path | None:
    """Append a lightweight, non-blocking normalized stop trace into `stream/`."""
    if event.is_continuation:
        return None

    if not event.summary and not event.session_id and not event.reason:
        return None

    short_id = event.session_id[:8] if event.session_id else "session"
    ts = now if now is not None else datetime.now(timezone.utc).astimezone()
    day_str = ts.strftime("%Y-%m-%d")
    time_str = ts.strftime("%H:%M:%S")
    device = device_slug or get_device_slug()

    stream_dir = config.stream_dir
    target_file = stream_dir / f"{day_str}-{device}.md"

    guard = PrivacyGuard(config)
    if guard.is_private_path(target_file):
        return None

    stream_dir.mkdir(parents=True, exist_ok=True)

    meta_parts = [time_str, adapter_label, short_id]
    if event.reason:
        meta_parts.append(event.reason)
    meta_label = " | ".join(meta_parts)

    if event.summary:
        entry = f"- `[{meta_label}]` {_clean_single_line(event.summary)}\n"
    else:
        entry = f"- `[{meta_label}]` session checkpoint\n"

    needs_header = not target_file.exists() or target_file.stat().st_size == 0
    with target_file.open("a", encoding="utf-8") as fh:
        if needs_header:
            fh.write(f"# Stream — {day_str} ({device})\n\n")
        fh.write(entry)

    return target_file


def record_stop_trace(
    config: VaultConfig,
    payload: dict[str, Any],
    *,
    adapter: str = "generic",
    now: datetime | None = None,
    device_slug: str | None = None,
) -> Path | None:
    """Translate a raw stop payload via its adapter and record an append-only trace."""
    event = get_adapter(adapter).parse_stop(payload)
    return record_stop_event(
        config,
        event,
        adapter_label=adapter,
        now=now,
        device_slug=device_slug,
    )


def handle_session_start(
    payload: dict[str, Any],
    *,
    adapter: str,
    explicit_vault: str | Path | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """End-to-end `SessionStart` hook handler (fails open to `{}`)."""
    from metis.config import load_config

    harness = get_adapter(adapter)
    event = harness.parse_session_start(payload)
    vault_root = resolve_vault_root_from_candidates(
        event.vault_candidates,
        explicit_vault=explicit_vault,
    )
    if vault_root is None:
        return {}
    cfg = load_config(vault_root)
    context = build_session_context(cfg, max_tokens=max_tokens)
    return harness.format_session_start(context)


def handle_pre_invocation(
    payload: dict[str, Any],
    *,
    adapter: str,
    explicit_vault: str | Path | None = None,
    max_tokens: int | None = None,
    limit: int = DEFAULT_PRE_INVOCATION_LIMIT,
    auto_sync: bool = True,
) -> dict[str, Any]:
    """End-to-end per-turn FTS5 injection hook handler (fails open to `{}`)."""
    from metis.config import load_config

    harness = get_adapter(adapter)
    event = harness.parse_pre_invocation(payload)
    if not event.is_first_turn or not event.query:
        return {}

    vault_root = resolve_vault_root_from_candidates(
        event.vault_candidates,
        explicit_vault=explicit_vault,
    )
    if vault_root is None:
        return {}

    cfg = load_config(vault_root)
    context = build_pre_invocation_context(
        cfg,
        event.query,
        max_tokens=max_tokens,
        limit=limit,
        auto_sync=auto_sync,
    )
    return harness.format_pre_invocation(context)


def handle_stop(
    payload: dict[str, Any],
    *,
    adapter: str,
    explicit_vault: str | Path | None = None,
    now: datetime | None = None,
    device_slug: str | None = None,
) -> dict[str, Any]:
    """End-to-end `Stop` hook handler (always returns `{}` to allow clean stop)."""
    from metis.config import load_config

    harness = get_adapter(adapter)
    event = harness.parse_stop(payload)
    vault_root = resolve_vault_root_from_candidates(
        event.vault_candidates,
        explicit_vault=explicit_vault,
    )
    if vault_root is not None:
        cfg = load_config(vault_root)
        record_stop_event(
            cfg,
            event,
            adapter_label=adapter,
            now=now,
            device_slug=device_slug,
        )
    return {}


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def install_hooks(
    vault_root: str | Path,
    *,
    adapters: tuple[str, ...] = ("antigravity", "claude"),
    python_cmd: str | None = None,
) -> list[Path]:
    """Non-destructively install Metis hook configs into a vault directory."""
    root = Path(vault_root).expanduser().resolve()
    written: list[Path] = []

    for adapter in adapters:
        if adapter == "antigravity":
            target = root / ".agents" / "hooks.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            merged = merge_antigravity_hooks_config(
                _read_json_file(target),
                python_cmd=python_cmd,
            )
            target.write_text(
                json.dumps(merged, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            written.append(target)
        elif adapter == "claude":
            target = root / ".claude" / "settings.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            merged = merge_claude_settings_config(
                _read_json_file(target),
                python_cmd=python_cmd,
            )
            target.write_text(
                json.dumps(merged, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            written.append(target)
        else:
            raise ValueError(f"Unsupported hook adapter: {adapter!r}")

    return written


def _probe_python_imports_metis(python_cmd: str, *, cwd: Path) -> str | None:
    """Verify `python_cmd` can import `metis`; return a non-fatal warning string if not."""
    repo_root = Path(__file__).resolve().parent.parent
    install_hint = f"pip install -e {repo_root}"
    cleaned = python_cmd.strip()
    if not cleaned:
        return (
            f"Configured Python command {python_cmd!r} is empty. "
            f"Install Metis with: {install_hint}"
        )

    is_direct_exec = False
    try:
        is_direct_exec = Path(cleaned).is_file() or bool(shutil.which(cleaned))
    except (OSError, ValueError):
        is_direct_exec = False

    if is_direct_exec:
        argv = [cleaned]
    else:
        if "\x00" in cleaned:
            return (
                f"Configured Python command {python_cmd!r} contains invalid NUL bytes. "
                f"Install Metis with: {install_hint}"
            )
        try:
            raw_parts = shlex.split(cleaned, posix=(sys.platform != "win32"))
        except ValueError as exc:
            return (
                f"Configured Python command {python_cmd!r} could not be parsed ({exc}). "
                f"Install Metis with: {install_hint}"
            )
        argv = [part.strip("\"'") for part in raw_parts if part.strip("\"'")]
        if not argv:
            return (
                f"Configured Python command {python_cmd!r} is empty. "
                f"Install Metis with: {install_hint}"
            )

    try:
        proc = subprocess.run(
            [*argv, "-c", "import metis"],
            cwd=str(cwd) if cwd.is_dir() else None,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            f"Python command {python_cmd!r} could not run 'import metis' ({exc}). "
            f"Install Metis for that interpreter with: {install_hint}"
        )

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        return (
            f"Python command {python_cmd!r} cannot import 'metis' ({detail}). "
            f"Install Metis for that interpreter with: {install_hint}"
        )
    return None


def setup_vault_hooks(
    vault_root: str | Path,
    *,
    adapters: tuple[str, ...] = ("antigravity", "claude"),
    python_cmd: str | None = None,
    sync_index: bool = True,
    require_config: bool = False,
) -> dict[str, Any]:
    """Configure harness hooks, warm the FTS5 index, and verify Python integration."""
    from metis.config import load_config

    cfg = load_config(vault_root, require_file=require_config)
    adapters_tuple = tuple(dict.fromkeys(adapters))
    resolved_py = (
        python_cmd.strip()
        if isinstance(python_cmd, str) and python_cmd.strip()
        else default_python_command()
    )

    written = install_hooks(
        cfg.vault_root,
        adapters=adapters_tuple,
        python_cmd=resolved_py,
    )

    events_by_adapter: dict[str, list[str]] = {}
    for adapter in adapters_tuple:
        if adapter == "antigravity":
            events_by_adapter[adapter] = ["SessionStart", "PreInvocation", "Stop"]
        elif adapter == "claude":
            events_by_adapter[adapter] = ["SessionStart", "UserPromptSubmit", "Stop"]

    index_stats = index_vault(cfg) if sync_index else None

    warnings: list[str] = []
    if not cfg.config_path.is_file():
        warnings.append(
            f"No config.toml found in {cfg.vault_root}. "
            f"Run 'metis init --vault {cfg.vault_root}' so hooks can auto-discover this vault."
        )
    probe_warning = _probe_python_imports_metis(resolved_py, cwd=cfg.vault_root)
    if probe_warning:
        warnings.append(probe_warning)

    return {
        "vault_root": str(cfg.vault_root),
        "config_path": str(cfg.config_path),
        "config_exists": cfg.config_path.is_file(),
        "python_cmd": format_python_command_for_shell(resolved_py),
        "installed": [str(p) for p in written],
        "events": events_by_adapter,
        "index_stats": index_stats.to_dict() if index_stats is not None else None,
        "warnings": warnings,
    }
