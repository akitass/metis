"""Lightweight external repository bridge (`metis bridge`).

Code repositories live outside the vault (workspace boundary). A bridge installs
Metis hook entries into such a repository so agents working there still receive the
user's rules, profile, and project context from the vault:

    <python> -P -m metis hook <event> --adapter <adapter> --vault "<vault_root>" --project "<slug>" --bridged

Design invariants:
- No daemons, no symlinks into the vault, no copies of vault content in the repository.
- Non-destructive: only entries whose command contains `metis hook` and `--bridged` are
  added or removed; every other hook (including non-bridged Metis entries) is preserved,
  and invalid JSON/TOML is never overwritten.
- Installed bridges are recorded in an out-of-vault registry
  (`<runtime_state_dir>/bridges.json`) so `metis bridge list|remove` can inspect and
  cleanly uninstall them. Files created by the bridge are deleted on removal once they
  hold nothing else.
- Claude Code entries go to `.claude/settings.local.json` (machine-local settings),
  Antigravity to `.agents/hooks.json`, Codex to `.codex/hooks.json` (+ `[features] hooks = true`).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tomllib
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from metis._io import atomic_write_text
from metis.adapters import (
    METIS_MODULE_ARGS,
    format_python_command_for_shell,
    normalize_windows_command_path,
)
from metis.adapters.antigravity import ANTIGRAVITY_HOOK_KEY, build_antigravity_hooks_config
from metis.adapters.claude import build_claude_hooks_config
from metis.adapters.codex import build_codex_hooks_config, ensure_codex_config_toml
from metis.config import ConfigError, VaultConfig

BRIDGE_ADAPTERS: tuple[str, ...] = ("antigravity", "claude", "codex")
BRIDGE_REGISTRY_FILENAME = "bridges.json"
BRIDGE_FLAG = "--bridged"
HOOK_MARKER = "metis hook"
REGISTRY_VERSION = 1

_PROJECT_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Characters that would break or expand inside a double-quoted argument in sh or cmd.exe.
_UNSAFE_QUOTED_CHARS = frozenset('"`$%!\r\n\x00')


def _claude_target(repo: Path) -> Path:
    return repo / ".claude" / "settings.local.json"


def _antigravity_target(repo: Path) -> Path:
    return repo / ".agents" / "hooks.json"


def _codex_hooks_target(repo: Path) -> Path:
    return repo / ".codex" / "hooks.json"


def _codex_config_target(repo: Path) -> Path:
    return repo / ".codex" / "config.toml"


def resolve_bridge_adapters(raw_adapters: Sequence[str]) -> tuple[str, ...]:
    """Expand `--adapter` selections (`all` or explicit bridge adapter names)."""
    if not raw_adapters or "all" in raw_adapters:
        return BRIDGE_ADAPTERS
    resolved: list[str] = []
    for name in raw_adapters:
        if name not in BRIDGE_ADAPTERS:
            raise ValueError(f"Unsupported bridge adapter: {name!r}")
        if name not in resolved:
            resolved.append(name)
    return tuple(resolved)


def validate_project_slug(project: str) -> str:
    """Validate a bridge project slug (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`)."""
    cleaned = (project or "").strip()
    if not _PROJECT_SLUG_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(
            f"Invalid project slug {project!r}: use letters, digits, '.', '_' or '-' "
            "(max 64 characters, starting with a letter or digit)."
        )
    return cleaned


def _registry_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def validate_bridge_repo(config: VaultConfig, repo_path: str | Path) -> tuple[Path, list[str]]:
    """Resolve and validate an external repository path against the workspace boundary.

    Returns `(resolved_repo, warnings)`; raises `ValueError` / `FileNotFoundError`.
    """
    raw = str(repo_path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Repository path must be a non-empty path.")
    repo = Path(raw).expanduser().resolve()
    if not repo.exists():
        raise FileNotFoundError(f"Repository path does not exist: {repo}")
    if not repo.is_dir():
        raise ValueError(f"Repository path is not a directory: {repo}")
    vault_root = config.vault_root.resolve()
    if repo == vault_root:
        raise ValueError(
            "Repository path is the vault root itself; vault sessions already use "
            "'metis setup' hooks. Bridge an external repository instead."
        )
    if _is_within(repo, vault_root):
        raise ValueError(
            f"Repository path {repo} is inside the vault ({vault_root}). Keep code repositories "
            "outside the vault (workspace boundary) and bridge them from there."
        )
    if _is_within(vault_root, repo):
        raise ValueError(
            f"Repository path {repo} contains the vault ({vault_root}). Bridge a code repository "
            "that sits beside the vault, not a parent folder (workspace boundary)."
        )
    if repo == Path.home().resolve():
        raise ValueError(
            f"Refusing to bridge the home folder {repo}: harness configs there (e.g. ~/.codex) are global."
        )
    return repo, []


def _quote_arg(value: str, *, label: str) -> str:
    if any(ch in _UNSAFE_QUOTED_CHARS for ch in value) or value.endswith("\\"):
        raise ValueError(
            f"{label} {value!r} contains characters that cannot be safely quoted in hook commands."
        )
    return f'"{value}"'


def bridge_python_command(python_cmd: str | None) -> str:
    """Python command for bridge hooks, with forward-slash paths on Windows."""
    return normalize_windows_command_path(format_python_command_for_shell(python_cmd))


def build_bridge_hook_args(config: VaultConfig, project: str) -> str:
    """Return the `--vault "<root>" --project "<slug>" --bridged` hook argument suffix."""
    slug = validate_project_slug(project)
    # Forward slashes work in sh, cmd.exe, and PowerShell, and never escape the closing quote.
    vault_text = config.vault_root.resolve().as_posix()
    return (
        f"--vault {_quote_arg(vault_text, label='Vault path')} "
        f"--project {_quote_arg(slug, label='Project slug')} {BRIDGE_FLAG}"
    )


def _vault_marker(config: VaultConfig) -> str:
    return f'--vault "{config.vault_root.resolve().as_posix()}"'


def _is_bridge_command(command: Any, vault_marker: str | None = None) -> bool:
    text = str(command or "")
    if HOOK_MARKER not in text or BRIDGE_FLAG not in text:
        return False
    return vault_marker is None or vault_marker in text


# --- Per-adapter strip helpers (pure functions on parsed JSON) -------------------------


def _strip_matcher_groups(
    entries: Any,
    vault_marker: str | None,
) -> tuple[list[Any], int]:
    """Strip bridged handlers from Claude/Codex matcher groups; return `(kept, removed)`."""
    if not isinstance(entries, list):
        return [], 0
    kept: list[Any] = []
    removed = 0
    for entry in entries:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        if _is_bridge_command(entry.get("command"), vault_marker):
            removed += 1
            continue
        hooks = entry.get("hooks")
        if not isinstance(hooks, list):
            kept.append(entry)
            continue
        remaining = [
            h for h in hooks if not (isinstance(h, dict) and _is_bridge_command(h.get("command"), vault_marker))
        ]
        removed += len(hooks) - len(remaining)
        if len(remaining) == len(hooks):
            kept.append(entry)
        elif remaining:
            cleaned = dict(entry)
            cleaned["hooks"] = remaining
            kept.append(cleaned)
    return kept, removed


def _strip_flat_entries(entries: Any, vault_marker: str | None) -> tuple[list[Any], int]:
    """Strip bridged entries from Antigravity flat handler lists; return `(kept, removed)`."""
    if not isinstance(entries, list):
        return [], 0
    kept = [
        e for e in entries if not (isinstance(e, dict) and _is_bridge_command(e.get("command"), vault_marker))
    ]
    return kept, len(entries) - len(kept)


def _strip_events(
    section: dict[str, Any],
    stripper: Callable[[Any, str | None], tuple[list[Any], int]],
    vault_marker: str | None,
) -> tuple[dict[str, Any], int]:
    """Strip bridged entries from every event list, dropping lists emptied by the strip."""
    out: dict[str, Any] = {}
    removed_total = 0
    for event_name, entries in section.items():
        if not isinstance(entries, list):
            out[event_name] = entries
            continue
        kept, removed = stripper(entries, vault_marker)
        removed_total += removed
        if removed and not kept:
            continue
        out[event_name] = kept if removed else entries
    return out, removed_total


def _strip_claude(data: dict[str, Any], vault_marker: str | None) -> tuple[dict[str, Any], int]:
    merged = dict(data)
    hooks = merged.get("hooks")
    if not isinstance(hooks, dict):
        return merged, 0
    new_hooks, removed = _strip_events(hooks, _strip_matcher_groups, vault_marker)
    if removed:
        if new_hooks:
            merged["hooks"] = new_hooks
        else:
            merged.pop("hooks", None)
    return merged, removed


def _strip_codex(data: dict[str, Any], vault_marker: str | None) -> tuple[dict[str, Any], int]:
    return _strip_claude(data, vault_marker)


def _strip_antigravity(data: dict[str, Any], vault_marker: str | None) -> tuple[dict[str, Any], int]:
    merged = dict(data)
    group = merged.get(ANTIGRAVITY_HOOK_KEY)
    if not isinstance(group, dict):
        return merged, 0
    new_group, removed = _strip_events(group, _strip_flat_entries, vault_marker)
    if removed:
        if new_group:
            merged[ANTIGRAVITY_HOOK_KEY] = new_group
        else:
            merged.pop(ANTIGRAVITY_HOOK_KEY, None)
    return merged, removed


def _append_events(
    section: dict[str, Any],
    desired: dict[str, list[Any]],
    *,
    path: Path,
) -> dict[str, Any]:
    out = dict(section)
    for event_name, entries in desired.items():
        current = out.get(event_name)
        if current is not None and not isinstance(current, list):
            raise ValueError(f"Refusing to modify {path}: hook event {event_name!r} is not a list.")
        out[event_name] = [*(current or []), *entries]
    return out


def _foreign_bridge_vaults(data: dict[str, Any], vault_marker: str) -> list[str]:
    """Return bridged hook commands in `data` that point at another vault."""
    return [
        text
        for text in _iter_json_strings(data)
        if _is_bridge_command(text) and vault_marker not in text
    ]


def _section(data: dict[str, Any], key: str, path: Path) -> dict[str, Any]:
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Refusing to modify {path}: {key!r} must be a JSON object.")
    return value


def _assert_codex_hooks_not_disabled(toml_text: str | None, path: Path) -> None:
    if toml_text is None:
        return
    try:
        parsed = tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Refusing to modify invalid TOML in {path}: {exc}") from exc
    features = parsed.get("features")
    if isinstance(features, dict) and features.get("hooks") is False:
        raise ValueError(
            f"{path} explicitly disables Codex hooks ([features] hooks = false). Enable them yourself "
            "or bridge without the codex adapter (--adapter claude antigravity)."
        )


# --- File I/O --------------------------------------------------------------------------


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """Return the parsed JSON object, `None` if missing; raise `ValueError` if invalid."""
    if not path.exists():
        return None
    if path.is_dir():
        raise ValueError(f"Expected a JSON file but found a directory: {path}")
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Refusing to modify invalid JSON in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Refusing to modify {path}: root value must be a JSON object.")
    return parsed


def _render_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _read_text_or_none(path: Path) -> str | None:
    if not path.exists():
        return None
    if path.is_dir():
        raise ValueError(f"Expected a file but found a directory: {path}")
    try:
        return path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Could not read {path}: {exc}") from exc


# --- Registry --------------------------------------------------------------------------


def bridge_registry_path(config: VaultConfig) -> Path:
    """Out-of-vault registry of installed bridges for this vault."""
    return config.runtime_state_dir / BRIDGE_REGISTRY_FILENAME


def load_bridge_registry(config: VaultConfig) -> list[dict[str, Any]]:
    path = bridge_registry_path(config)
    if not path.is_file():
        return []
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return []
    bridges = parsed.get("bridges") if isinstance(parsed, dict) else None
    if not isinstance(bridges, list):
        return []
    return [b for b in bridges if isinstance(b, dict) and isinstance(b.get("repo_path"), str)]


def _save_bridge_registry(config: VaultConfig, bridges: list[dict[str, Any]]) -> None:
    payload = {
        "version": REGISTRY_VERSION,
        "vault_root": str(config.vault_root.resolve()),
        "bridges": sorted(bridges, key=lambda b: str(b.get("repo_path", "")).lower()),
    }
    atomic_write_text(bridge_registry_path(config), json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _find_registry_entry(bridges: list[dict[str, Any]], repo: Path) -> dict[str, Any] | None:
    key = _registry_key(repo)
    for entry in bridges:
        if _registry_key(Path(str(entry.get("repo_path")))) == key:
            return entry
    return None


# --- Install / list / remove -----------------------------------------------------------


def install_bridge(
    config: VaultConfig,
    repo_path: str | Path,
    *,
    project: str,
    adapters: Sequence[str] = BRIDGE_ADAPTERS,
    python_cmd: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Install bridged Metis hooks into an external repository (idempotent, non-destructive)."""
    repo, warnings = validate_bridge_repo(config, repo_path)
    slug = validate_project_slug(project)
    selected = resolve_bridge_adapters(list(adapters))
    resolved_py = bridge_python_command(python_cmd)
    extra_args = build_bridge_hook_args(config, slug)
    marker = _vault_marker(config)

    bridges = load_bridge_registry(config)
    previous = _find_registry_entry(bridges, repo)
    if previous is not None and str(previous.get("project", "")) != slug:
        # A new project slug must reach every adapter bridged before, not just the selected ones.
        prior = [a for a in previous.get("adapters", []) if a in BRIDGE_ADAPTERS]
        selected = tuple(a for a in BRIDGE_ADAPTERS if a in selected or a in prior)
    previously_created = {
        _registry_key(Path(str(f.get("path"))))
        for f in (previous or {}).get("files", [])
        if isinstance(f, dict) and f.get("created")
    }

    # Plan every write first so invalid JSON/TOML aborts before anything changes.
    planned: list[tuple[Path, str, str | None, str]] = []  # (path, new_text, old_text, adapter)

    def _plan_json(path: Path, adapter: str, transform: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        existing = _read_json_object(path)
        old_text = _read_text_or_none(path)
        foreign = _foreign_bridge_vaults(existing or {}, marker)
        if foreign:
            raise ValueError(
                f"{path} already bridges this repository to another vault. Run 'metis bridge remove' "
                "from that vault first."
            )
        planned.append((path, _render_json(transform(existing or {})), old_text, adapter))

    if "claude" in selected:
        desired = build_claude_hooks_config(python_cmd=resolved_py, extra_args=extra_args)

        def _claude(data: dict[str, Any]) -> dict[str, Any]:
            target = _claude_target(repo)
            stripped, _ = _strip_claude(data, None)
            stripped["hooks"] = _append_events(_section(stripped, "hooks", target), desired, path=target)
            return stripped

        _plan_json(_claude_target(repo), "claude", _claude)

    if "antigravity" in selected:
        desired_ag = build_antigravity_hooks_config(python_cmd=resolved_py, extra_args=extra_args)[
            ANTIGRAVITY_HOOK_KEY
        ]

        def _antigravity(data: dict[str, Any]) -> dict[str, Any]:
            target = _antigravity_target(repo)
            stripped, _ = _strip_antigravity(data, None)
            group = _section(stripped, ANTIGRAVITY_HOOK_KEY, target)
            stripped[ANTIGRAVITY_HOOK_KEY] = _append_events(group, desired_ag, path=target)
            return stripped

        _plan_json(_antigravity_target(repo), "antigravity", _antigravity)

    if "codex" in selected:
        desired_cx = build_codex_hooks_config(python_cmd=resolved_py, extra_args=extra_args)["hooks"]

        def _codex(data: dict[str, Any]) -> dict[str, Any]:
            target = _codex_hooks_target(repo)
            stripped, _ = _strip_codex(data, None)
            stripped["hooks"] = _append_events(_section(stripped, "hooks", target), desired_cx, path=target)
            return stripped

        _plan_json(_codex_hooks_target(repo), "codex", _codex)
        toml_path = _codex_config_target(repo)
        old_toml = _read_text_or_none(toml_path)
        _assert_codex_hooks_not_disabled(old_toml, toml_path)
        planned.append((toml_path, ensure_codex_config_toml(old_toml), old_toml, "codex"))

    files: list[dict[str, Any]] = []
    for path, new_text, old_text, adapter in planned:
        created = old_text is None or _registry_key(path) in previously_created
        if old_text is None or new_text != old_text:
            atomic_write_text(path, new_text)
        files.append({"path": str(path), "adapter": adapter, "created": created})

    # Keep files recorded by an earlier install for adapters not re-selected now.
    if previous:
        current_keys = {_registry_key(Path(f["path"])) for f in files}
        for old_file in previous.get("files", []):
            if isinstance(old_file, dict) and _registry_key(Path(str(old_file.get("path")))) not in current_keys:
                files.append(old_file)

    installed_at = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    record = {
        "repo_path": str(repo),
        "project": slug,
        "adapters": sorted({str(f.get("adapter")) for f in files if f.get("adapter")}),
        "python_cmd": resolved_py,
        "installed_at": installed_at,
        "files": files,
    }
    bridges = [b for b in bridges if b is not previous]
    bridges.append(record)
    try:
        _save_bridge_registry(config, bridges)
    except OSError as exc:
        warnings.append(
            f"Could not update the bridge registry at {bridge_registry_path(config)} ({exc}); "
            "'metis bridge list' will not show this bridge."
        )

    warnings.append(
        "Bridge hook files contain machine-specific paths; keep them out of version control "
        "(for example via .gitignore or .git/info/exclude)."
    )
    return {
        "vault_root": str(config.vault_root.resolve()),
        "repo_path": str(repo),
        "project": slug,
        "adapters": list(selected),
        "python_cmd": record["python_cmd"],
        "hook_args": extra_args,
        "installed": [str(path) for path, *_ in planned],
        "registry_path": str(bridge_registry_path(config)),
        "warnings": warnings,
    }


def _iter_json_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _iter_json_strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _iter_json_strings(v)]
    return []


def _bridge_commands(path: Path, vault_marker: str) -> list[str]:
    try:
        data = _read_json_object(path)
    except ValueError:
        return []
    return [text for text in _iter_json_strings(data) if _is_bridge_command(text, vault_marker)]


def _is_outdated_command(command: str) -> bool:
    return f" {METIS_MODULE_ARGS} hook " not in command


def _quote_cli_arg(value: str) -> str:
    """Quote one argument of a command the user copies into their own shell."""
    if os.name != "nt":
        return shlex.quote(value)
    # Forward slashes and plain quotes survive Git Bash, PowerShell, and cmd.exe alike.
    value = normalize_windows_command_path(value)
    return f"'{value}'" if '"' in value else f'"{value}"'


def _entry_refresh_commands(config: VaultConfig, entry: dict[str, Any], marker: str) -> list[str]:
    adapters_by_python: dict[str, list[str]] = {}
    for item in entry["files"]:
        adapter = item["adapter"]
        if adapter not in BRIDGE_ADAPTERS or not str(item["path"]).endswith(".json"):
            continue
        for command in _bridge_commands(Path(item["path"]), marker):
            if not _is_outdated_command(command):
                continue
            python_cmd = command.partition(f" -m {HOOK_MARKER} ")[0].strip()
            adapters = adapters_by_python.setdefault(python_cmd, [])
            if adapter not in adapters:
                adapters.append(adapter)

    commands: list[str] = []
    for python_cmd, adapters in adapters_by_python.items():
        # `"C:/Program Files/.../python.exe"`: unwrap so quotes are never nested.
        if re.fullmatch(r'"[^"]+"', python_cmd):
            python_cmd = python_cmd[1:-1]
        commands.append(
            f"metis bridge install {_quote_cli_arg(entry['repo_path'])} "
            f"--project {validate_project_slug(entry['project'])} "
            f"--vault {_quote_cli_arg(str(config.vault_root.resolve()))} "
            f"--adapter {' '.join(adapters)} --python {_quote_cli_arg(python_cmd)}"
        )
    return commands


def outdated_bridge_warnings(config: VaultConfig) -> list[str]:
    """Describe how to refresh outdated bridges (read-only; a damaged record never raises)."""
    # RecursionError: deeply nested JSON. The others: hand-edited records and unreadable files.
    damaged = (ConfigError, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError)
    try:
        marker = _vault_marker(config)
        entries = load_bridge_registry(config)
    except damaged as exc:
        return [f"Could not read the bridge registry ({type(exc).__name__}); bridges were not checked."]
    warnings: list[str] = []
    for entry in entries:
        try:
            commands = _entry_refresh_commands(config, entry, marker)
        except damaged as exc:
            warnings.append(
                f"Could not check the bridge in {entry['repo_path']} ({type(exc).__name__}); "
                "re-run 'metis bridge install' for it."
            )
            continue
        warnings.extend(
            f"Bridge in {entry['repo_path']} uses an outdated hook command. Refresh it with: {command}"
            for command in commands
        )
    return warnings


def list_bridges(config: VaultConfig) -> list[dict[str, Any]]:
    """Return registered bridges with a live status (`ok`, `outdated`, `repo-missing`, `hooks-missing`)."""
    marker = _vault_marker(config)
    out: list[dict[str, Any]] = []
    for entry in sorted(load_bridge_registry(config), key=lambda b: str(b.get("repo_path")).lower()):
        repo = Path(str(entry["repo_path"]))
        hook_files = [
            Path(str(f.get("path")))
            for f in entry.get("files", [])
            if isinstance(f, dict) and str(f.get("path", "")).endswith(".json")
        ]
        commands = [_bridge_commands(p, marker) for p in hook_files]
        if not repo.is_dir():
            status = "repo-missing"
        elif not commands or not all(commands):
            status = "hooks-missing"
        elif any(_is_outdated_command(cmd) for cmds in commands for cmd in cmds):
            status = "outdated"
        else:
            status = "ok"
        out.append(
            {
                "repo_path": str(repo),
                "project": str(entry.get("project", "")),
                "adapters": list(entry.get("adapters", [])),
                "installed_at": str(entry.get("installed_at", "")),
                "status": status,
                "files": [str(f.get("path")) for f in entry.get("files", []) if isinstance(f, dict)],
            }
        )
    return out


def _remove_from_json(
    path: Path,
    stripper: Callable[[dict[str, Any], str | None], tuple[dict[str, Any], int]],
    vault_marker: str,
    *,
    created: bool,
) -> tuple[int, str]:
    """Strip bridged entries from one JSON hook file; return `(removed_count, action)`."""
    data = _read_json_object(path)
    if data is None:
        return 0, "missing"
    new_data, removed = stripper(data, vault_marker)
    if not removed:
        return 0, "unchanged"
    if created and not new_data:
        path.unlink()
        _remove_empty_dir(path.parent)
        return removed, "deleted"
    atomic_write_text(path, _render_json(new_data))
    return removed, "updated"


def _remove_empty_dir(directory: Path) -> None:
    try:
        directory.rmdir()
    except OSError:
        pass


def remove_bridge(config: VaultConfig, repo_path: str | Path) -> dict[str, Any]:
    """Remove this vault's bridged hook entries from a repository and its registry record."""
    raw = str(repo_path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Repository path must be a non-empty path.")
    repo = Path(raw).expanduser().resolve()
    bridges = load_bridge_registry(config)
    entry = _find_registry_entry(bridges, repo)
    marker = _vault_marker(config)

    created_keys = {
        _registry_key(Path(str(f.get("path"))))
        for f in (entry or {}).get("files", [])
        if isinstance(f, dict) and f.get("created")
    }
    targets: list[tuple[Path, Callable[[dict[str, Any], str | None], tuple[dict[str, Any], int]]]] = [
        (_claude_target(repo), _strip_claude),
        (_antigravity_target(repo), _strip_antigravity),
        (_codex_hooks_target(repo), _strip_codex),
    ]

    results: list[dict[str, Any]] = []
    total_removed = 0
    if repo.is_dir():
        for path, stripper in targets:
            removed, action = _remove_from_json(
                path, stripper, marker, created=_registry_key(path) in created_keys
            )
            total_removed += removed
            if action != "missing":
                results.append({"path": str(path), "removed_entries": removed, "action": action})

        toml_path = _codex_config_target(repo)
        codex_hooks_gone = not _codex_hooks_target(repo).exists()
        if _registry_key(toml_path) in created_keys and codex_hooks_gone and toml_path.is_file():
            current = _read_text_or_none(toml_path)
            if current == ensure_codex_config_toml(None):
                toml_path.unlink()
                _remove_empty_dir(toml_path.parent)
                results.append({"path": str(toml_path), "removed_entries": 0, "action": "deleted"})

    if entry is None and total_removed == 0:
        raise FileNotFoundError(f"No Metis bridge for this vault found in: {repo}")

    if entry is not None:
        try:
            _save_bridge_registry(config, [b for b in bridges if b is not entry])
        except OSError:
            pass

    return {
        "vault_root": str(config.vault_root.resolve()),
        "repo_path": str(repo),
        "project": str((entry or {}).get("project", "")),
        "registered": entry is not None,
        "removed_entries": total_removed,
        "files": results,
        "repo_exists": repo.is_dir(),
    }


def format_bridge_install(result: dict[str, Any]) -> str:
    lines = [
        f"Bridged repository {result['repo_path']} -> vault {result['vault_root']} "
        f"(project: {result['project']})",
    ]
    lines.extend(f"Installed hook config: {path}" for path in result["installed"])
    lines.append(f"Hook arguments: {result['hook_args']}")
    return "\n".join(lines)


def format_bridge_list(bridges: list[dict[str, Any]]) -> str:
    if not bridges:
        return "No bridges installed for this vault."
    lines = [f"Bridges: {len(bridges)}"]
    for bridge in bridges:
        adapters = ", ".join(bridge["adapters"]) or "-"
        lines.append(
            f"- {bridge['repo_path']} [project: {bridge['project']}] ({adapters}) "
            f"status={bridge['status']} installed={bridge['installed_at'][:19]}"
        )
    return "\n".join(lines)


def format_bridge_remove(result: dict[str, Any]) -> str:
    lines = [
        f"Removed bridge {result['repo_path']} "
        f"({result['removed_entries']} hook entr{'y' if result['removed_entries'] == 1 else 'ies'} removed)"
    ]
    for item in result["files"]:
        lines.append(f"- {item['action']}: {item['path']}")
    if not result["repo_exists"]:
        lines.append("Repository no longer exists; dropped the registry record only.")
    return "\n".join(lines)
