"""Cross-platform lifecycle hooks and agent adapter configs (Python 3 stdlib).

Supports:
- Antigravity (`.agents/hooks.json`)
- Claude Code (`.claude/settings.json`)
- Plain text/JSON mode for scripting or custom harnesses

Design invariants:
- Pure Python 3 standard library; works identically on Windows, macOS, and Linux.
- Strictly enforces `PrivacyGuard` (private notes never enter context injection).
- `Stop` hook is deterministic, non-blocking, and writes append-only per-device
  daily files (`stream/YYYY-MM-DD-<device>.md`) to avoid multi-device Git conflicts.
- Hooks fail open: unexpected errors never block or trap the active agent session.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from metis.config import VaultConfig, find_vault_root
from metis.frontmatter import parse_frontmatter
from metis.lint import _count_pending_proposals
from metis.privacy import PrivacyGuard
from metis.search import estimate_tokens, truncate_to_tokens

DEVICE_ID_ENV_VAR = "METIS_DEVICE_ID"
ANTIGRAVITY_HOOK_KEY = "metis-memory"
CLAUDE_HOOK_MARKER = "metis hook"

_DEVICE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_WHITESPACE_RE = re.compile(r"\s+")


def default_python_command() -> str:
    """Return the conventional Python launcher name for the current OS."""
    return "python" if sys.platform == "win32" else "python3"


def get_device_slug() -> str:
    """Return a sanitized lowercase device identifier for conflict-free stream files."""
    raw = os.environ.get(DEVICE_ID_ENV_VAR) or socket.gethostname() or "local"
    slug = _DEVICE_SLUG_RE.sub("-", raw.strip()).strip("-").lower()
    return slug[:32] or "local"


def resolve_vault_from_hook_payload(
    payload: dict[str, Any],
    *,
    explicit_vault: str | Path | None = None,
) -> Path | None:
    """Locate the vault root from explicit arg, hook payload metadata, or cwd."""
    if explicit_vault is not None:
        return Path(explicit_vault).expanduser().resolve()

    candidates: list[Path] = []
    cwd_val = payload.get("cwd")
    if isinstance(cwd_val, str) and cwd_val.strip():
        candidates.append(Path(cwd_val))

    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for item in ws_paths:
            if isinstance(item, str) and item.strip():
                candidates.append(Path(item))

    candidates.append(Path.cwd())

    for candidate in candidates:
        try:
            found = find_vault_root(candidate)
        except OSError:
            continue
        if found is not None:
            return found
    return None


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
    if not context.strip():
        return {}

    if adapter == "antigravity":
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": context,
                    }
                }
            ]
        }

    if adapter == "claude":
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context,
            }
        }

    return {"context": context}


def _clean_single_line(text: str, *, max_chars: int = 240) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", text).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def record_stop_trace(
    config: VaultConfig,
    payload: dict[str, Any],
    *,
    adapter: str = "generic",
    now: datetime | None = None,
    device_slug: str | None = None,
) -> Path | None:
    """Append a lightweight, non-blocking session trace entry into `stream/`.

    Writes to `stream/YYYY-MM-DD-<device>.md` to avoid merge conflicts across
    devices. Skips continuation loops (`continuationActive` / `stop_hook_active`)
    and empty payloads without metadata.
    """
    if payload.get("continuationActive") is True or payload.get("stop_hook_active") is True:
        return None

    conv_id = str(
        payload.get("conversationId")
        or payload.get("session_id")
        or ""
    ).strip()
    short_id = conv_id[:8] if conv_id else "session"

    reason = str(payload.get("terminationReason") or "").strip()
    user_input = str(payload.get("lastUserInput") or "").strip()
    assistant_msg = str(payload.get("last_assistant_message") or "").strip()
    summary_raw = user_input or assistant_msg

    # Skip writing blank noise if the payload carries neither session info nor message text.
    if not summary_raw and not conv_id and not reason:
        return None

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

    meta_parts = [time_str, adapter, short_id]
    if reason:
        meta_parts.append(reason)
    meta_label = " | ".join(meta_parts)

    if summary_raw:
        entry = f"- `[{meta_label}]` {_clean_single_line(summary_raw)}\n"
    else:
        entry = f"- `[{meta_label}]` session checkpoint\n"

    needs_header = not target_file.exists() or target_file.stat().st_size == 0
    with target_file.open("a", encoding="utf-8") as fh:
        if needs_header:
            fh.write(f"# Stream — {day_str} ({device})\n\n")
        fh.write(entry)

    return target_file


def handle_session_start(
    payload: dict[str, Any],
    *,
    adapter: str,
    explicit_vault: str | Path | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """End-to-end `SessionStart` hook handler (fails open to `{}`)."""
    from metis.config import load_config

    vault_root = resolve_vault_from_hook_payload(payload, explicit_vault=explicit_vault)
    if vault_root is None:
        return {}
    cfg = load_config(vault_root)
    context = build_session_context(cfg, max_tokens=max_tokens)
    return format_session_start_output(context, adapter=adapter)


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

    vault_root = resolve_vault_from_hook_payload(payload, explicit_vault=explicit_vault)
    if vault_root is not None:
        cfg = load_config(vault_root)
        record_stop_trace(
            cfg,
            payload,
            adapter=adapter,
            now=now,
            device_slug=device_slug,
        )
    return {}


def build_antigravity_hooks_config(
    *,
    python_cmd: str | None = None,
    timeout: int = 10,
) -> dict[str, Any]:
    """Build the Metis entry for `.agents/hooks.json`."""
    py = python_cmd or default_python_command()
    return {
        ANTIGRAVITY_HOOK_KEY: {
            "SessionStart": [
                {
                    "type": "command",
                    "command": f"{py} -m metis hook session-start --adapter antigravity",
                    "timeout": timeout,
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": f"{py} -m metis hook stop --adapter antigravity",
                    "timeout": timeout,
                }
            ],
        }
    }


def merge_antigravity_hooks_config(
    existing: dict[str, Any] | None,
    *,
    python_cmd: str | None = None,
    timeout: int = 10,
) -> dict[str, Any]:
    """Idempotently merge Metis hooks into an existing `.agents/hooks.json` dict."""
    merged = dict(existing) if isinstance(existing, dict) else {}
    merged.update(build_antigravity_hooks_config(python_cmd=python_cmd, timeout=timeout))
    return merged


def build_claude_hooks_config(
    *,
    python_cmd: str | None = None,
) -> dict[str, Any]:
    """Build the Metis `hooks` entries for `.claude/settings.json`."""
    py = python_cmd or default_python_command()
    return {
        "SessionStart": [
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{py} -m metis hook session-start --adapter claude",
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
                        "command": f"{py} -m metis hook stop --adapter claude",
                    }
                ],
            }
        ],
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


def merge_claude_settings_config(
    existing: dict[str, Any] | None,
    *,
    python_cmd: str | None = None,
) -> dict[str, Any]:
    """Idempotently merge Metis hooks into an existing `.claude/settings.json` dict."""
    merged = dict(existing) if isinstance(existing, dict) else {}
    hooks_section = dict(merged.get("hooks")) if isinstance(merged.get("hooks"), dict) else {}
    new_hooks = build_claude_hooks_config(python_cmd=python_cmd)

    for event_name, desired_entries in new_hooks.items():
        current_list = hooks_section.get(event_name)
        preserved = [
            item
            for item in (current_list if isinstance(current_list, list) else [])
            if not _is_metis_claude_entry(item)
        ]
        hooks_section[event_name] = [*preserved, *desired_entries]

    merged["hooks"] = hooks_section
    return merged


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
