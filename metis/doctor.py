"""Read-only end-to-end health audit for Metis vaults (`metis doctor`).

Design invariants:
- Pure Python 3.11+ standard library only; cross-platform UTF-8 safety.
- Strictly read-only: NEVER creates, writes, modifies, touches, or deletes any
  vault file, directory, hook config, or SQLite database. Existing SQLite DBs
  are opened exclusively with `?mode=ro` URI mode.
- Zero hardcoded vault paths: resolves all paths and thresholds from `VaultConfig`.
- Active privacy leak detection: flags any private, hidden, or vault-escaping
  path present in `documents` or `documents_fts`, including notes whose
  `visibility: private` frontmatter changed without re-indexing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any

from metis._io import _is_link_or_junction, rel_posix
from metis.adapters.antigravity import (
    ANTIGRAVITY_EXPECTED_EVENTS,
    ANTIGRAVITY_HOOK_KEY,
    _is_metis_antigravity_entry,
)
from metis.adapters.claude import (
    CLAUDE_EXPECTED_EVENTS,
    CLAUDE_OPTIONAL_EVENTS,
    _is_metis_claude_entry,
    find_backslash_hook_commands,
)
from metis.adapters.codex import (
    CODEX_ALLOWED_ROOT_KEYS,
    CODEX_EXPECTED_EVENTS,
    inspect_codex_config_toml_readonly,
    is_metis_codex_entry,
)
from metis.adapters.hermes import (
    HERMES_EXPECTED_EVENTS,
    inspect_hermes_artifacts_readonly,
)
from metis.compact import compact_vault
from metis.config import DEVICE_ID_ENV_VAR, ConfigError, VaultConfig
from metis.hooks import _probe_python_imports_metis, measure_session_start_fit
from metis.lint import LintReport, run_lint
from metis.privacy import PrivacyGuard
from metis.tasks import TaskAuditSummary, audit_tasks_readonly

# `-P` is optional so hooks written before v0.10.3 are still recognized.
_METIS_MODULE_RE = re.compile(r"(?:\s+-P)*\s+-m\s+metis(?:\s|$)")
_EMPTY_METIS_MODULE_RE = re.compile(r"^\s*(?:-P\s+)*-m\s+metis(?:\s|$)")


@dataclass(frozen=True)
class ConfigAudit:
    """Audit of `config.toml` presence and out-of-vault runtime state boundaries."""

    config_exists: bool
    config_path: str
    runtime_state_dir: str
    runtime_state_outside_vault: bool
    nested_git_repos: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    stream_ledgers: dict[str, Any] | None = None

    @property
    def has_issues(self) -> bool:
        return bool(self.issues)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_exists": self.config_exists,
            "config_path": self.config_path,
            "runtime_state_dir": self.runtime_state_dir,
            "runtime_state_outside_vault": self.runtime_state_outside_vault,
            "nested_git_repos": list(self.nested_git_repos),
            "stream_ledgers": dict(self.stream_ledgers or {}),
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class HookAdapterAudit:
    """Health audit for an installed or expected harness hook adapter."""

    adapter: str
    config_path: str
    file_exists: bool
    valid_json: bool
    installed: bool
    expected_events: tuple[str, ...]
    present_events: tuple[str, ...] = ()
    missing_events: tuple[str, ...] = ()
    python_commands: tuple[str, ...] = ()
    python_ok: bool | None = None
    issues: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def has_issues(self) -> bool:
        return bool(self.issues)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "adapter": self.adapter,
            "config_path": self.config_path,
            "file_exists": self.file_exists,
            "valid_json": self.valid_json,
            "installed": self.installed,
            "expected_events": list(self.expected_events),
            "present_events": list(self.present_events),
            "missing_events": list(self.missing_events),
            "python_commands": list(self.python_commands),
            "python_ok": self.python_ok,
            "issues": list(self.issues),
        }
        if self.details:
            payload["details"] = dict(self.details)
        return payload


@dataclass(frozen=True)
class SearchIndexAudit:
    """Read-only health, staleness, and privacy-leak audit for SQLite FTS5."""

    db_path: str
    exists: bool
    readable: bool
    indexed_documents: int = 0
    fts_rows: int = 0
    public_notes: int = 0
    missing_from_index: int = 0
    outdated_in_index: int = 0
    extra_in_index: int = 0
    stale: bool = False
    privacy_leaks: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()

    @property
    def has_issues(self) -> bool:
        return bool(self.issues) or bool(self.privacy_leaks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path,
            "exists": self.exists,
            "readable": self.readable,
            "indexed_documents": self.indexed_documents,
            "fts_rows": self.fts_rows,
            "public_notes": self.public_notes,
            "missing_from_index": self.missing_from_index,
            "outdated_in_index": self.outdated_in_index,
            "extra_in_index": self.extra_in_index,
            "stale": self.stale,
            "privacy_leaks": list(self.privacy_leaks),
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class MemoryHygieneAudit:
    """Read-only memory hygiene audit: `[compact]` thresholds and real `SessionStart` truncation.

    `needs_compact` is True only when `metis compact` would rewrite a `mind/` file or move old
    stream files. Oversized files it cannot reduce appear only in `budget_warnings`.
    """

    archive_dir: str
    needs_compact: bool
    mind_overflows: tuple[dict[str, Any], ...] = ()
    old_stream_count: int = 0
    old_stream_files: tuple[str, ...] = ()
    budget_warnings: tuple[dict[str, Any], ...] = ()
    recommendation: str = ""
    issues: tuple[str, ...] = ()

    @property
    def has_issues(self) -> bool:
        return bool(self.issues)

    def to_dict(self) -> dict[str, Any]:
        return {
            "archive_dir": self.archive_dir,
            "needs_compact": self.needs_compact,
            "mind_overflows": [dict(item) for item in self.mind_overflows],
            "old_stream_count": self.old_stream_count,
            "old_stream_files": list(self.old_stream_files),
            "budget_warnings": [dict(item) for item in self.budget_warnings],
            "recommendation": self.recommendation,
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class DoctorReport:
    """Structured end-to-end read-only health audit report for a Metis vault."""

    lint: LintReport
    config: ConfigAudit
    hooks: dict[str, HookAdapterAudit]
    search_index: SearchIndexAudit
    memory_hygiene: MemoryHygieneAudit
    tasks: TaskAuditSummary = field(default_factory=lambda: TaskAuditSummary(tasks_dir_exists=False))
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def vault_root(self) -> str:
        return self.lint.vault_root

    @property
    def scanned_files(self) -> int:
        return self.lint.scanned_files

    @property
    def has_issues(self) -> bool:
        return (
            self.lint.has_issues
            or self.config.has_issues
            or any(hook.has_issues for hook in self.hooks.values())
            or self.search_index.has_issues
            or self.memory_hygiene.has_issues
            or self.tasks.has_issues
        )

    @property
    def has_pending(self) -> bool:
        return self.lint.has_pending

    def to_dict(self) -> dict[str, Any]:
        payload = self.lint.to_dict()
        payload["ok"] = not self.has_issues
        payload["config"] = self.config.to_dict()
        payload["hooks"] = {
            name: audit.to_dict() for name, audit in self.hooks.items()
        }
        payload["search_index"] = self.search_index.to_dict()
        payload["memory_hygiene"] = self.memory_hygiene.to_dict()
        payload["tasks"] = self.tasks.to_dict()
        payload["warnings"] = list(self.warnings)
        payload["errors"] = list(self.errors)
        return payload


def _find_nested_git_repos(config: VaultConfig) -> tuple[str, ...]:
    """Read-only scan for nested `.git` directories/files inside vault subdirectories.

    Excludes the vault root `.git` itself, skips symlinks/junctions, and prunes
    private paths to uphold the hard privacy boundary. Never mutates disk.
    """
    vault_root = config.vault_root.resolve()
    if not vault_root.is_dir():
        return ()

    guard = PrivacyGuard(config)
    nested: list[str] = []

    for dirpath, dirnames, filenames in os.walk(
        vault_root,
        topdown=True,
        followlinks=False,
        onerror=lambda _err: None,
    ):
        current = Path(dirpath)
        is_root = current.resolve() == vault_root

        if not is_root:
            if ".git" in dirnames or ".git" in filenames:
                try:
                    rel_repo = (current / ".git").relative_to(vault_root).as_posix()
                except ValueError:
                    rel_repo = rel_posix(current / ".git", vault_root)
                nested.append(rel_repo)

        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname.startswith("."):
                continue
            sub = current / dname
            if _is_link_or_junction(sub):
                continue
            if guard.is_private_path(sub):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

    return tuple(sorted(dict.fromkeys(nested)))


def _count_malformed_jsonl_lines(path: Path) -> int:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return 1
    bad = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            bad += 1
            continue
        if not isinstance(parsed, dict):
            bad += 1
    return bad


def _audit_stream_ledgers(config: VaultConfig) -> tuple[dict[str, Any], list[str]]:
    """Read-only summary of checkpoint/learning ledgers (base file + device shards)."""
    warnings: list[str] = []
    root = config.vault_root.resolve()
    info: dict[str, Any] = {
        "shard_stream_by_device": config.hooks.shard_stream_by_device,
        "device": config.stream_device_slug() if config.hooks.shard_stream_by_device else "",
    }
    for kind, files in (
        ("checkpoints", config.checkpoint_ledger_files),
        ("learnings", config.learning_ledger_files),
    ):
        rels: list[str] = []
        for ledger in files:
            try:
                rel = ledger.resolve().relative_to(root).as_posix()
            except (OSError, ValueError):
                rel = str(ledger)
            rels.append(rel)
            bad = _count_malformed_jsonl_lines(ledger)
            if bad:
                warnings.append(
                    f"Stream ledger {rel} has {bad} malformed line(s); readers skip them."
                )
        info[kind] = rels
    if config.hooks.shard_stream_by_device and not os.environ.get(DEVICE_ID_ENV_VAR, "").strip():
        warnings.append(
            f"shard_stream_by_device is on but {DEVICE_ID_ENV_VAR} is unset; shard names follow the "
            f"hostname ('{info['device']}'). Set a unique, stable {DEVICE_ID_ENV_VAR} on each device "
            "so cloned or renamed machines never share or multiply shards."
        )
    return info, warnings


def _audit_config(config: VaultConfig) -> tuple[ConfigAudit, list[str]]:
    warnings: list[str] = []
    issues: list[str] = []

    config_exists = config.config_path.is_file()
    if not config_exists:
        warnings.append(
            f"No config.toml found at {config.config_path}; using default schema "
            f"(run 'metis init --vault {config.vault_root}' to create one)."
        )

    runtime_outside = True
    try:
        runtime_dir = str(config.runtime_state_dir)
    except ConfigError as exc:
        runtime_outside = False
        runtime_dir = str(exc)
        issues.append(str(exc))

    try:
        _ = (
            config.mind_dir,
            config.stream_dir,
            config.wiki_dir,
            config.tasks_dir,
            config.inbox_dir,
            config.projects_dir,
            config.areas_dir,
            config.archive_dir,
            config.compact_archive_dir,
            config.private_dir,
            config.profile_file,
            config.memory_file,
            config.decisions_file,
            config.state_file,
            config.proposals_file,
            config.rules_file,
            config.handoff_file,
            config.checkpoints_file,
            config.learnings_file,
            config.checkpoints_write_file(),
            config.learnings_write_file(),
            config.wiki_index_file,
            config.private_paths,
            config.protected_file_paths,
        )
    except ConfigError as exc:
        issues.append(str(exc))

    stream_ledgers: dict[str, Any] | None = None
    try:
        stream_ledgers, ledger_warnings = _audit_stream_ledgers(config)
        warnings.extend(ledger_warnings)
    except (ConfigError, OSError) as exc:
        issues.append(str(exc))

    nested_git_repos = _find_nested_git_repos(config)
    if nested_git_repos:
        preview = ", ".join(nested_git_repos[:5])
        if len(nested_git_repos) > 5:
            preview += f", ... (+{len(nested_git_repos) - 5} more)"
        noun = "repository" if len(nested_git_repos) == 1 else "repositories"
        warnings.append(
            f"Workspace boundary warning: found {len(nested_git_repos)} nested Git {noun} "
            f"inside the vault ({preview}). Keep external code repositories outside the vault "
            "(read-only warning; Metis never deletes or moves files)."
        )

    return (
        ConfigAudit(
            config_exists=config_exists,
            config_path=str(config.config_path),
            runtime_state_dir=runtime_dir,
            runtime_state_outside_vault=runtime_outside,
            nested_git_repos=nested_git_repos,
            issues=tuple(issues),
            stream_ledgers=stream_ledgers,
        ),
        warnings,
    )


def _extract_python_command(command: str) -> str | None:
    """Extract the Python launcher/executable command preceding `[-P] -m metis`, or `'__direct_metis__'`."""
    if not isinstance(command, str):
        return None
    if _EMPTY_METIS_MODULE_RE.match(command):
        return ""
    match = _METIS_MODULE_RE.search(command)
    if match is None:
        stripped = command.strip()
        if re.match(r'^(?:"[^"]*metis(?:\.exe)?"|metis(?:\.exe)?)\s+hook\b', stripped, re.IGNORECASE):
            return "__direct_metis__"
        return None
    raw_py = command[: match.start()].strip()
    if len(raw_py) >= 2 and raw_py[0] == "'" and raw_py[-1] == "'":
        inner = raw_py[1:-1]
        if any(ch.isspace() for ch in inner):
            return f'"{inner}"'
        return inner
    return raw_py


def _read_hook_json_readonly(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read and parse a JSON object from `path` without writing anything."""
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"Could not read {path}: {exc}"

    try:
        parsed = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        return None, f"Invalid JSON in {path}: {exc}"

    if not isinstance(parsed, dict):
        return None, f"Invalid JSON in {path}: root value must be a JSON object."
    return parsed, None


def _probe_hook_python_commands(
    commands: tuple[str, ...],
    *,
    vault_root: Path,
    probe_python: bool,
    adapter_label: str,
) -> tuple[bool | None, list[str]]:
    """Probe extracted Python commands with `import metis`; never modifies disk."""
    if not probe_python:
        return None, []
    if not commands:
        return False, [
            f"{adapter_label} Metis hook entry does not specify a Python command."
        ]

    issues: list[str] = []
    for cmd in commands:
        if cmd == "__direct_metis__":
            import shutil

            if shutil.which("metis") is None:
                issues.append(
                    f"{adapter_label}: Direct 'metis' CLI entrypoint not found on PATH."
                )
            continue
        if not cmd:
            issues.append(
                f"{adapter_label} Metis hook entry has an empty Python command."
            )
            continue
        err = _probe_python_imports_metis(cmd, cwd=vault_root)
        if err:
            issues.append(f"{adapter_label}: {err}")
    return (not issues), issues


def _audit_antigravity_hooks(
    config: VaultConfig,
    *,
    probe_python: bool,
) -> tuple[HookAdapterAudit, list[str]]:
    path = config.vault_root.resolve() / ".agents" / "hooks.json"
    expected = ANTIGRAVITY_EXPECTED_EVENTS
    warnings: list[str] = []

    if path.is_symlink() and not path.exists():
        return (
            HookAdapterAudit(
                adapter="antigravity",
                config_path=str(path),
                file_exists=True,
                valid_json=False,
                installed=False,
                expected_events=expected,
                issues=(f"Antigravity hook path is a broken symlink: {path}",),
            ),
            warnings,
        )

    if not path.exists():
        return (
            HookAdapterAudit(
                adapter="antigravity",
                config_path=str(path),
                file_exists=False,
                valid_json=True,
                installed=False,
                expected_events=expected,
            ),
            warnings,
        )

    if path.is_dir():
        return (
            HookAdapterAudit(
                adapter="antigravity",
                config_path=str(path),
                file_exists=True,
                valid_json=False,
                installed=False,
                expected_events=expected,
                issues=(f"Hook path is a directory, expected JSON file: {path}",),
            ),
            warnings,
        )

    parsed, json_err = _read_hook_json_readonly(path)
    if json_err is not None or parsed is None:
        return (
            HookAdapterAudit(
                adapter="antigravity",
                config_path=str(path),
                file_exists=True,
                valid_json=False,
                installed=False,
                expected_events=expected,
                issues=(json_err or f"Invalid JSON in {path}",),
            ),
            warnings,
        )

    def _contains_metis_hook_anywhere(obj: Any) -> bool:
        if isinstance(obj, dict):
            cmd = obj.get("command")
            if isinstance(cmd, str) and "metis hook" in cmd:
                return True
            return any(_contains_metis_hook_anywhere(v) for v in obj.values())
        if isinstance(obj, list):
            return any(_contains_metis_hook_anywhere(v) for v in obj)
        return False

    if ANTIGRAVITY_HOOK_KEY in parsed:
        groups_to_inspect: list[tuple[str, Any]] = [(ANTIGRAVITY_HOOK_KEY, parsed[ANTIGRAVITY_HOOK_KEY])]
    else:
        groups_to_inspect = [
            (key, val)
            for key, val in parsed.items()
            if _contains_metis_hook_anywhere(val)
        ]
        if not groups_to_inspect:
            warnings.append(
                f"Antigravity hook file ({path.name}) contains unrelated hooks only; Metis hooks not installed."
            )
            return (
                HookAdapterAudit(
                    adapter="antigravity",
                    config_path=str(path),
                    file_exists=True,
                    valid_json=True,
                    installed=False,
                    expected_events=expected,
                ),
                warnings,
            )

    present_events: list[str] = []
    commands: list[str] = []
    issues: list[str] = []
    any_metis_entry = False

    for group_name, group in groups_to_inspect:
        if not isinstance(group, dict):
            issues.append(
                f"Invalid '{group_name}' section in {path}: expected a JSON object."
            )
            continue

        if group.get("enabled") is False:
            warnings.append(
                f"Antigravity hook group '{group_name}' in {path.name} is disabled (enabled: false)."
            )

        for event_name, entries in group.items():
            if event_name == "enabled":
                continue
            if not isinstance(entries, list):
                if _contains_metis_hook_anywhere(entries):
                    issues.append(
                        f"Antigravity event '{event_name}' in {path} must be a flat list of handlers."
                    )
                continue

            for item in entries:
                if _is_metis_antigravity_entry(item):
                    any_metis_entry = True
                    if event_name in expected and event_name not in present_events:
                        present_events.append(event_name)
                    cmd = _extract_python_command(str(item.get("command", "")))
                    if cmd is not None and cmd not in commands:
                        commands.append(cmd)
                elif isinstance(item, dict) and "hooks" in item and _contains_metis_hook_anywhere(item):
                    any_metis_entry = True
                    issues.append(
                        f"Antigravity event '{event_name}' in {path} uses a matcher/hooks wrapper; "
                        "Antigravity expects a flat handler list."
                    )

    if not any_metis_entry and not issues:
        warnings.append(
            f"Antigravity hook file ({path.name}) has no Metis hook entries."
        )
        return (
            HookAdapterAudit(
                adapter="antigravity",
                config_path=str(path),
                file_exists=True,
                valid_json=True,
                installed=False,
                expected_events=expected,
            ),
            warnings,
        )

    missing = tuple(ev for ev in expected if ev not in present_events)
    if any_metis_entry and missing:
        issues.append(
            f"Antigravity Metis hooks are incomplete in {path}; missing event(s): {', '.join(missing)}."
        )

    py_cmds = tuple(commands)
    python_ok: bool | None = None
    if any_metis_entry and (py_cmds or not issues):
        python_ok, py_issues = _probe_hook_python_commands(
            py_cmds,
            vault_root=config.vault_root.resolve(),
            probe_python=probe_python,
            adapter_label="Antigravity",
        )
        issues.extend(py_issues)

    return (
        HookAdapterAudit(
            adapter="antigravity",
            config_path=str(path),
            file_exists=True,
            valid_json=True,
            installed=True,
            expected_events=expected,
            present_events=tuple(ev for ev in expected if ev in present_events),
            missing_events=missing,
            python_commands=py_cmds,
            python_ok=python_ok,
            issues=tuple(issues),
        ),
        warnings,
    )


def _audit_claude_hooks(
    config: VaultConfig,
    *,
    probe_python: bool,
) -> tuple[HookAdapterAudit, list[str]]:
    path = config.vault_root.resolve() / ".claude" / "settings.json"
    expected = CLAUDE_EXPECTED_EVENTS
    warnings: list[str] = []

    if path.is_symlink() and not path.exists():
        return (
            HookAdapterAudit(
                adapter="claude",
                config_path=str(path),
                file_exists=True,
                valid_json=False,
                installed=False,
                expected_events=expected,
                issues=(f"Claude Code hook path is a broken symlink: {path}",),
            ),
            warnings,
        )

    if not path.exists():
        return (
            HookAdapterAudit(
                adapter="claude",
                config_path=str(path),
                file_exists=False,
                valid_json=True,
                installed=False,
                expected_events=expected,
            ),
            warnings,
        )

    if path.is_dir():
        return (
            HookAdapterAudit(
                adapter="claude",
                config_path=str(path),
                file_exists=True,
                valid_json=False,
                installed=False,
                expected_events=expected,
                issues=(f"Hook path is a directory, expected JSON file: {path}",),
            ),
            warnings,
        )

    parsed, json_err = _read_hook_json_readonly(path)
    if json_err is not None or parsed is None:
        return (
            HookAdapterAudit(
                adapter="claude",
                config_path=str(path),
                file_exists=True,
                valid_json=False,
                installed=False,
                expected_events=expected,
                issues=(json_err or f"Invalid JSON in {path}",),
            ),
            warnings,
        )

    if "hooks" not in parsed:
        warnings.append(
            f"Claude Code settings ({path.name}) contains unrelated settings only; Metis hooks not installed."
        )
        return (
            HookAdapterAudit(
                adapter="claude",
                config_path=str(path),
                file_exists=True,
                valid_json=True,
                installed=False,
                expected_events=expected,
            ),
            warnings,
        )

    hooks_section = parsed["hooks"]
    if not isinstance(hooks_section, dict):
        return (
            HookAdapterAudit(
                adapter="claude",
                config_path=str(path),
                file_exists=True,
                valid_json=True,
                installed=False,
                expected_events=expected,
                issues=(f"Invalid 'hooks' section in {path}: expected a JSON object.",),
            ),
            warnings,
        )

    present_events: list[str] = []
    commands: list[str] = []
    issues: list[str] = []
    any_metis_entry = False

    for event_name, entries in hooks_section.items():
        if not isinstance(entries, list):
            continue
        for item in entries:
            if _is_metis_claude_entry(item):
                any_metis_entry = True
                if (
                    event_name in expected or event_name in CLAUDE_OPTIONAL_EVENTS
                ) and event_name not in present_events:
                    present_events.append(event_name)
                nested = item.get("hooks")
                if not isinstance(nested, list):
                    continue
                for hook_obj in nested:
                    if not isinstance(hook_obj, dict):
                        continue
                    cmd_str = str(hook_obj.get("command", ""))
                    if "metis hook" not in cmd_str:
                        continue
                    cmd = _extract_python_command(cmd_str)
                    if cmd is not None and cmd not in commands:
                        commands.append(cmd)
            elif isinstance(item, dict) and "metis hook" in str(item.get("command", "")):
                any_metis_entry = True
                issues.append(
                    f"Claude Code event '{event_name}' in {path} uses a flat handler without a "
                    "'hooks' wrapper; expected matcher + hooks array."
                )

    if not any_metis_entry and not issues:
        warnings.append(
            f"Claude Code settings ({path.name}) has unrelated hooks only; Metis hooks not installed."
        )
        return (
            HookAdapterAudit(
                adapter="claude",
                config_path=str(path),
                file_exists=True,
                valid_json=True,
                installed=False,
                expected_events=expected,
            ),
            warnings,
        )

    missing = tuple(ev for ev in expected if ev not in present_events)
    if any_metis_entry and missing:
        issues.append(
            f"Claude Code Metis hooks are incomplete in {path}; missing event(s): {', '.join(missing)}."
        )
    # Optional bonus events (v0.8.0+) never fail older setups: surface an upgrade hint only.
    missing_optional = tuple(ev for ev in CLAUDE_OPTIONAL_EVENTS if ev not in present_events)
    if any_metis_entry and missing_optional:
        warnings.append(
            f"Claude Code hooks in {path} predate optional event(s) {', '.join(missing_optional)}; "
            "run 'metis hook install --adapter claude' to add the pre-compaction reminder."
        )

    py_cmds = tuple(commands)
    python_ok: bool | None = None
    if any_metis_entry and (py_cmds or not issues):
        python_ok, py_issues = _probe_hook_python_commands(
            py_cmds,
            vault_root=config.vault_root.resolve(),
            probe_python=probe_python,
            adapter_label="Claude Code",
        )
        issues.extend(py_issues)

    return (
        HookAdapterAudit(
            adapter="claude",
            config_path=str(path),
            file_exists=True,
            valid_json=True,
            installed=True,
            expected_events=expected,
            present_events=tuple(
                ev for ev in (*expected, *CLAUDE_OPTIONAL_EVENTS) if ev in present_events
            ),
            missing_events=missing,
            python_commands=py_cmds,
            python_ok=python_ok,
            issues=tuple(issues),
            details={
                "optional_events": list(CLAUDE_OPTIONAL_EVENTS),
                "missing_optional_events": list(missing_optional),
            },
        ),
        warnings,
    )


def _audit_claude_backslash_commands(config: VaultConfig) -> tuple[str, ...]:
    """Flag Metis hook commands with Windows backslash paths (broken under Git Bash)."""
    issues: list[str] = []
    claude_dir = config.vault_root.resolve() / ".claude"
    for name, remedy in (
        ("settings.json", "Run 'metis upgrade' or 'metis setup --adapter claude' to rewrite them"),
        # Metis never writes this file inside a vault, so no command can repair it.
        ("settings.local.json", "Edit the file to use forward slashes ('/') or remove these entries"),
    ):
        path = claude_dir / name
        if not path.is_file():
            continue
        parsed, _ = _read_hook_json_readonly(path)
        found = find_backslash_hook_commands(parsed or {})
        if found:
            events = ", ".join(dict.fromkeys(event for event, _ in found))
            issues.append(
                f"Claude Code hook command(s) in {path} use Windows backslash paths "
                f"(event(s): {events}; e.g. {found[0][1]}). Claude Code runs hooks in Git Bash, "
                f"which strips backslashes, so they fail with 'command not found'. {remedy}."
            )
    return tuple(issues)


def _audit_codex_hooks(
    config: VaultConfig,
    *,
    probe_python: bool,
) -> tuple[HookAdapterAudit, list[str]]:
    vault_root = config.vault_root.resolve()
    path = vault_root / ".codex" / "hooks.json"
    config_toml_path = vault_root / ".codex" / "config.toml"
    expected = CODEX_EXPECTED_EVENTS
    warnings: list[str] = []

    if path.is_symlink() and not path.exists():
        return (
            HookAdapterAudit(
                adapter="codex",
                config_path=str(path),
                file_exists=True,
                valid_json=False,
                installed=False,
                expected_events=expected,
                issues=(f"Codex hook path is a broken symlink: {path}",),
            ),
            warnings,
        )

    if not path.exists():
        return (
            HookAdapterAudit(
                adapter="codex",
                config_path=str(path),
                file_exists=False,
                valid_json=True,
                installed=False,
                expected_events=expected,
            ),
            warnings,
        )

    if path.is_dir():
        return (
            HookAdapterAudit(
                adapter="codex",
                config_path=str(path),
                file_exists=True,
                valid_json=False,
                installed=False,
                expected_events=expected,
                issues=(f"Hook path is a directory, expected JSON file: {path}",),
            ),
            warnings,
        )

    parsed, json_err = _read_hook_json_readonly(path)
    if json_err is not None or parsed is None:
        return (
            HookAdapterAudit(
                adapter="codex",
                config_path=str(path),
                file_exists=True,
                valid_json=False,
                installed=False,
                expected_events=expected,
                issues=(json_err or f"Invalid JSON in {path}",),
            ),
            warnings,
        )

    def _contains_metis_hook_anywhere(obj: Any) -> bool:
        if isinstance(obj, dict):
            cmd = obj.get("command")
            if isinstance(cmd, str) and "metis hook" in cmd:
                return True
            return any(_contains_metis_hook_anywhere(v) for v in obj.values())
        if isinstance(obj, list):
            return any(_contains_metis_hook_anywhere(v) for v in obj)
        return False

    if "hooks" not in parsed:
        if _contains_metis_hook_anywhere(parsed):
            return (
                HookAdapterAudit(
                    adapter="codex",
                    config_path=str(path),
                    file_exists=True,
                    valid_json=True,
                    installed=True,
                    expected_events=expected,
                    missing_events=expected,
                    issues=(
                        f"Codex hooks file ({path}) must wrap lifecycle events inside a top-level 'hooks' object.",
                    ),
                ),
                warnings,
            )
        warnings.append(
            f"Codex hooks file ({path.name}) contains unrelated entries only; Metis hooks not installed."
        )
        return (
            HookAdapterAudit(
                adapter="codex",
                config_path=str(path),
                file_exists=True,
                valid_json=True,
                installed=False,
                expected_events=expected,
            ),
            warnings,
        )

    hooks_section = parsed["hooks"]
    if not isinstance(hooks_section, dict):
        return (
            HookAdapterAudit(
                adapter="codex",
                config_path=str(path),
                file_exists=True,
                valid_json=True,
                installed=False,
                expected_events=expected,
                issues=(f"Invalid 'hooks' section in {path}: expected a JSON object.",),
            ),
            warnings,
        )

    present_events: list[str] = []
    commands: list[str] = []
    issues: list[str] = []
    any_metis_entry = False

    for event_name, entries in hooks_section.items():
        if not isinstance(entries, list):
            if _contains_metis_hook_anywhere(entries):
                any_metis_entry = True
                issues.append(
                    f"Codex event '{event_name}' in {path} must be a list of matcher/hooks groups."
                )
            continue
        for item in entries:
            if is_metis_codex_entry(item):
                any_metis_entry = True
                if event_name in expected and event_name not in present_events:
                    present_events.append(event_name)
                nested = item.get("hooks")
                if not isinstance(nested, list):
                    continue
                for hook_obj in nested:
                    if not isinstance(hook_obj, dict):
                        continue
                    cmd_str = str(hook_obj.get("command", ""))
                    if "metis hook" not in cmd_str:
                        continue
                    cmd = _extract_python_command(cmd_str)
                    if cmd is not None and cmd not in commands:
                        commands.append(cmd)
            elif isinstance(item, dict) and "metis hook" in str(item.get("command", "")):
                any_metis_entry = True
                issues.append(
                    f"Codex event '{event_name}' in {path} uses a flat handler without a "
                    "'hooks' wrapper; expected matcher + hooks array."
                )

    if not any_metis_entry and not issues:
        warnings.append(
            f"Codex hooks file ({path.name}) has unrelated hooks only; Metis hooks not installed."
        )
        return (
            HookAdapterAudit(
                adapter="codex",
                config_path=str(path),
                file_exists=True,
                valid_json=True,
                installed=False,
                expected_events=expected,
            ),
            warnings,
        )

    unknown_root_keys = sorted(k for k in parsed.keys() if k not in CODEX_ALLOWED_ROOT_KEYS)
    if unknown_root_keys:
        issues.append(
            f"Codex hooks file ({path}) contains unsupported top-level key(s) "
            f"({', '.join(unknown_root_keys)}); Codex rejects unknown root keys."
        )

    missing = tuple(ev for ev in expected if ev not in present_events)
    if any_metis_entry and missing:
        issues.append(
            f"Codex Metis hooks are incomplete in {path}; missing event(s): {', '.join(missing)}."
        )

    py_cmds = tuple(commands)
    python_ok: bool | None = None
    if any_metis_entry and (py_cmds or not issues):
        python_ok, py_issues = _probe_hook_python_commands(
            py_cmds,
            vault_root=vault_root,
            probe_python=probe_python,
            adapter_label="Codex",
        )
        issues.extend(py_issues)

    toml_info = inspect_codex_config_toml_readonly(config_toml_path)
    issues.extend(toml_info["issues"])
    details = {
        "config_toml_path": toml_info["config_toml_path"],
        "config_toml_exists": toml_info["config_toml_exists"],
        "config_toml_valid": toml_info["config_toml_valid"],
        "features_hooks_enabled": toml_info["features_hooks_enabled"],
    }

    return (
        HookAdapterAudit(
            adapter="codex",
            config_path=str(path),
            file_exists=True,
            valid_json=True,
            installed=True,
            expected_events=expected,
            present_events=tuple(ev for ev in expected if ev in present_events),
            missing_events=missing,
            python_commands=py_cmds,
            python_ok=python_ok,
            issues=tuple(issues),
            details=details,
        ),
        warnings,
    )


def _audit_hermes_hooks(
    config: VaultConfig,
    *,
    probe_python: bool,
) -> tuple[HookAdapterAudit, list[str]]:
    vault_root = config.vault_root.resolve()
    info = inspect_hermes_artifacts_readonly(vault_root)
    warnings: list[str] = list(info["warnings"])

    if not info["any_present"]:
        return (
            HookAdapterAudit(
                adapter="hermes",
                config_path=info["report_path"],
                file_exists=False,
                valid_json=True,
                installed=False,
                expected_events=HERMES_EXPECTED_EVENTS,
            ),
            warnings,
        )

    issues: list[str] = list(info["issues"])
    py_cmds = tuple(info["python_commands"])
    python_ok: bool | None = None
    if py_cmds:
        python_ok, py_issues = _probe_hook_python_commands(
            py_cmds,
            vault_root=vault_root,
            probe_python=probe_python,
            adapter_label="Hermes",
        )
        issues.extend(py_issues)

    details = {
        "skill_path": info["skill_path"],
        "manifest_path": info["manifest_path"],
        "handler_path": info["handler_path"],
        "skill_ok": info["skill_ok"],
        "manifest_ok": info["manifest_ok"],
        "handler_ok": info["handler_ok"],
    }

    return (
        HookAdapterAudit(
            adapter="hermes",
            config_path=info["report_path"],
            file_exists=True,
            valid_json=bool(info["valid_config"]),
            installed=True,
            expected_events=HERMES_EXPECTED_EVENTS,
            present_events=tuple(info["present_events"]),
            missing_events=tuple(info["missing_events"]),
            python_commands=py_cmds,
            python_ok=python_ok,
            issues=tuple(issues),
            details=details,
        ),
        warnings,
    )


def _audit_hooks(
    config: VaultConfig,
    *,
    probe_python: bool,
) -> tuple[dict[str, HookAdapterAudit], list[str]]:
    agy_audit, agy_warnings = _audit_antigravity_hooks(config, probe_python=probe_python)
    claude_audit, claude_warnings = _audit_claude_hooks(config, probe_python=probe_python)
    backslash_issues = _audit_claude_backslash_commands(config)
    if backslash_issues:
        claude_audit = replace(claude_audit, issues=(*claude_audit.issues, *backslash_issues))
    codex_audit, codex_warnings = _audit_codex_hooks(config, probe_python=probe_python)
    hermes_audit, hermes_warnings = _audit_hermes_hooks(config, probe_python=probe_python)

    hooks = {
        "antigravity": agy_audit,
        "claude": claude_audit,
        "codex": codex_audit,
        "hermes": hermes_audit,
    }
    warnings: list[str] = [
        *agy_warnings,
        *claude_warnings,
        *codex_warnings,
        *hermes_warnings,
    ]

    if not any(audit.installed for audit in hooks.values()):
        if not any(audit.has_issues for audit in hooks.values()):
            warnings.append(
                "No harness hooks installed; run 'metis setup' to configure Antigravity/Claude Code/Codex/Hermes hooks."
            )

    return hooks, warnings


def _is_indexed_path_privacy_leak(
    guard: PrivacyGuard,
    vault_root: Path,
    raw_path: str,
) -> bool:
    """Return True if an indexed DB path escapes the vault, is hidden, or is private."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return True
    if "\x00" in raw_path or "\r" in raw_path or "\n" in raw_path:
        return True

    cleaned = raw_path.strip().replace("\\", "/")
    if cleaned.startswith("/") or cleaned == ".":
        return True

    raw_p = Path(raw_path)
    win_p = PureWindowsPath(cleaned)
    if (
        raw_p.is_absolute()
        or bool(raw_p.drive)
        or bool(raw_p.anchor)
        or win_p.is_absolute()
        or bool(win_p.drive)
    ):
        return True

    parts = [seg for seg in cleaned.split("/") if seg and seg != "."]
    if not parts or ".." in parts:
        return True
    if any(part.startswith(".") for part in parts):
        return True
    if any(part.endswith((".", " ")) for part in parts):
        return True
    if any(":" in part for part in parts):
        return True

    candidate = vault_root.joinpath(*parts)
    if not guard.is_within_vault(candidate):
        return True
    if guard.is_private_path(candidate):
        return True
    if guard.is_hidden_path(candidate):
        return True
    if candidate.is_symlink() and not candidate.exists():
        return True
    if candidate.exists() and candidate.is_file():
        if guard.is_private_file(candidate):
            return True
    return False


def _audit_search_index(
    config: VaultConfig,
    config_audit: ConfigAudit,
) -> tuple[SearchIndexAudit, list[str]]:
    warnings: list[str] = []

    if not config_audit.runtime_state_outside_vault:
        warnings.append(
            "Search index audit skipped because runtime state directory is invalid."
        )
        return (
            SearchIndexAudit(
                db_path="",
                exists=False,
                readable=False,
            ),
            warnings,
        )

    try:
        db_path = config.search_db_path
    except ConfigError as exc:
        return (
            SearchIndexAudit(
                db_path="",
                exists=False,
                readable=False,
                issues=(str(exc),),
            ),
            warnings,
        )

    if db_path.is_symlink() and not db_path.exists():
        return (
            SearchIndexAudit(
                db_path=str(db_path),
                exists=True,
                readable=False,
                issues=(f"Search index path is a broken symlink: {db_path}",),
            ),
            warnings,
        )

    if not db_path.exists():
        warnings.append("Search index not built yet; run 'metis index'.")
        return (
            SearchIndexAudit(
                db_path=str(db_path),
                exists=False,
                readable=False,
            ),
            warnings,
        )

    if not db_path.is_file():
        return (
            SearchIndexAudit(
                db_path=str(db_path),
                exists=True,
                readable=False,
                issues=(f"Search index path is not a regular file: {db_path}",),
            ),
            warnings,
        )

    doc_paths: set[str] = set()
    doc_hashes: dict[str, str] = {}
    fts_rows_list: list[str] = []

    conn: sqlite3.Connection | None = None
    try:
        wal_sidecar = Path(f"{db_path}-wal")
        has_active_wal = wal_sidecar.is_file() and wal_sidecar.stat().st_size > 0
        ro_query = "?mode=ro" if has_active_wal else "?mode=ro&immutable=1"
        ro_uri = db_path.resolve().as_uri() + ro_query
        conn = sqlite3.connect(ro_uri, uri=True)

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            )
        }
        missing_tables = [t for t in ("documents", "documents_fts") if t not in tables]
        if missing_tables:
            return (
                SearchIndexAudit(
                    db_path=str(db_path),
                    exists=True,
                    readable=False,
                    issues=(
                        f"Search index database {db_path} is missing required table(s): "
                        f"{', '.join(missing_tables)}. Run 'metis index --rebuild'.",
                    ),
                ),
                warnings,
            )

        for row in conn.execute("SELECT path, sha256 FROM documents"):
            rel = "" if row[0] is None else str(row[0])
            sha = "" if row[1] is None else str(row[1])
            doc_paths.add(rel)
            doc_hashes[rel] = sha

        for row in conn.execute("SELECT path FROM documents_fts"):
            fts_rows_list.append("" if row[0] is None else str(row[0]))
    except (sqlite3.Error, OSError, ValueError) as exc:
        return (
            SearchIndexAudit(
                db_path=str(db_path),
                exists=True,
                readable=False,
                issues=(
                    f"Search index database {db_path} is unreadable or corrupt ({exc}). "
                    "Run 'metis index --rebuild'.",
                ),
            ),
            warnings,
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    guard = PrivacyGuard(config)
    vault_root = config.vault_root.resolve()
    fts_paths = set(fts_rows_list)
    all_indexed = sorted(doc_paths | fts_paths)

    privacy_leaks = tuple(
        rel
        for rel in all_indexed
        if _is_indexed_path_privacy_leak(guard, vault_root, rel)
    )

    public_hashes: dict[str, str] = {}
    for md_path in guard.iter_public_markdown():
        text = guard.read_public_text(md_path)
        if text is None:
            continue
        rel = rel_posix(md_path, vault_root)
        public_hashes[rel] = hashlib.sha256(text.encode("utf-8")).hexdigest()

    missing_from_index = sum(
        1 for rel in public_hashes if rel not in doc_hashes or rel not in fts_paths
    )
    outdated_in_index = sum(
        1
        for rel, digest in public_hashes.items()
        if rel in doc_hashes and rel in fts_paths and doc_hashes[rel] != digest
    )
    non_leak_indexed = (doc_paths | fts_paths) - set(privacy_leaks)
    extra_in_index = sum(1 for rel in non_leak_indexed if rel not in public_hashes)
    stale = (missing_from_index + outdated_in_index + extra_in_index) > 0

    issues: list[str] = []
    if privacy_leaks:
        preview = ", ".join(privacy_leaks[:5])
        if len(privacy_leaks) > 5:
            preview += f", ... (+{len(privacy_leaks) - 5} more)"
        issues.append(
            f"CRITICAL privacy leak in search index ({len(privacy_leaks)} private/hidden/escaped "
            f"path(s): {preview}). Run 'metis index --rebuild' immediately."
        )

    if stale:
        warnings.append(
            f"Search index is stale ({missing_from_index} missing, {outdated_in_index} outdated, "
            f"{extra_in_index} extra); run 'metis index' to sync."
        )

    return (
        SearchIndexAudit(
            db_path=str(db_path),
            exists=True,
            readable=True,
            indexed_documents=len(doc_paths),
            fts_rows=len(fts_rows_list),
            public_notes=len(public_hashes),
            missing_from_index=missing_from_index,
            outdated_in_index=outdated_in_index,
            extra_in_index=extra_in_index,
            stale=stale,
            privacy_leaks=privacy_leaks,
            issues=tuple(issues),
        ),
        warnings,
    )


def _audit_memory_hygiene(
    config: VaultConfig,
    *,
    now: datetime | None = None,
) -> tuple[MemoryHygieneAudit, list[str]]:
    warnings: list[str] = []
    try:
        compact_report = compact_vault(config, dry_run=True, now=now)
    except (ConfigError, ValueError) as exc:
        issue = f"Memory hygiene configuration or archive boundary error: {exc}"
        return (
            MemoryHygieneAudit(
                archive_dir="",
                needs_compact=False,
                issues=(issue,),
            ),
            warnings,
        )

    mind_overflows = tuple(
        {
            "file": item.file,
            "total_entries": item.total_entries,
            "overflow_entries": item.total_entries - item.kept_entries,
        }
        for item in compact_report.mind_results
        if item.changed
    )

    budget_warnings_list: list[dict[str, Any]] = []
    budget_warned_files: set[str] = set()
    trim_files: list[str] = []  # Still too long after whatever `metis compact` can archive.
    dropped_files: list[str] = []  # No budget left; their own length is not the cause.

    for item in compact_report.mind_results:
        if item.max_chars > 0 and item.current_chars > item.max_chars:
            budget_warnings_list.append(
                {
                    "file": item.file,
                    "reason": "max_chars",
                    "current_chars": item.current_chars,
                    "max_chars": item.max_chars,
                    "total_entries": item.total_entries,
                    "compactable": item.changed,
                }
            )
            budget_warned_files.add(item.file)
            if item.kept_chars > item.max_chars:
                trim_files.append(item.file)
            if item.changed:
                still_over = (
                    f", then shorten it ({item.kept_chars} chars would remain)"
                    if item.kept_chars > item.max_chars
                    else ""
                )
                warnings.append(
                    f"Active mind file {item.file} exceeds max_chars "
                    f"({item.current_chars}/{item.max_chars} chars); "
                    f"run 'metis compact' to archive older entries{still_over}."
                )
            else:
                if item.total_entries == 0:
                    warnings.append(
                        f"Active mind file {item.file} exceeds max_chars "
                        f"({item.current_chars}/{item.max_chars} chars, "
                        "0 parseable entries); trim manually or split into structured entries "
                        "(cannot archive without H2/bullet entries via 'metis compact')."
                    )
                else:
                    warnings.append(
                        f"Active mind file {item.file} exceeds max_chars "
                        f"({item.current_chars}/{item.max_chars} chars, "
                        f"{item.total_entries} entry); trim or split entries "
                        "(cannot reduce below 1 entry via 'metis compact')."
                    )

    # Files the dry-run would really rewrite; the only ones `metis compact` can help with.
    compactable_files = {item.file for item in compact_report.mind_results if item.changed}
    guard = PrivacyGuard(config)
    root = config.vault_root.resolve()
    for fit in measure_session_start_fit(config, now=now):
        if not fit.truncated or fit.source is None:
            continue
        if guard.is_private_path(fit.source) or guard.is_hidden_path(fit.source):
            continue
        rel_file = rel_posix(fit.source, root)
        is_compactable = rel_file in compactable_files
        budget_warnings_list.append(
            {
                "file": rel_file,
                "reason": "session_start_budget",
                "estimated_tokens": fit.needed_tokens,
                "budget_tokens": fit.allocated_tokens,
                "current_chars": fit.chars,
                "compactable": is_compactable,
            }
        )
        budget_warned_files.add(rel_file)
        if fit.allocated_tokens == 0:
            dropped_files.append(rel_file)
            warnings.append(
                f"Active mind file {rel_file} (~{fit.needed_tokens} tokens) is left out of "
                "SessionStart: the header and other sections use the whole budget."
            )
            continue
        if is_compactable:
            action = (
                "run 'metis compact' to archive older entries, then shorten it if it is still cut."
            )
        else:
            trim_files.append(rel_file)
            action = "shorten or split it ('metis compact' has nothing to archive here)."
        warnings.append(
            f"Active mind file {rel_file} (~{fit.needed_tokens}/{fit.allocated_tokens} tokens) "
            f"is cut to fit the SessionStart budget; {action}"
        )

    budget_warnings = tuple(budget_warnings_list)
    old_stream_count = compact_report.total_moved_streams
    needs_compact = bool(mind_overflows) or old_stream_count > 0
    recommendations: list[str] = []
    if needs_compact:
        compact_advice = "Run 'metis compact' to archive overflowing entries and old stream logs."
        recommendations.append(compact_advice)
        if old_stream_count > 0 or any(
            overflow["file"] not in budget_warned_files for overflow in mind_overflows
        ):
            warnings.append(compact_advice)
    if trim_files:
        recommendations.append(
            "Shorten or split oversized active mind files: "
            f"{', '.join(dict.fromkeys(trim_files))}."
        )
    if dropped_files and not recommendations:
        recommendations.append(
            f"Raise [retrieval].max_tokens: SessionStart has no room for "
            f"{', '.join(dict.fromkeys(dropped_files))}."
        )
    recommendation = " ".join(recommendations)

    return (
        MemoryHygieneAudit(
            archive_dir=compact_report.archive_dir,
            needs_compact=needs_compact,
            mind_overflows=mind_overflows,
            old_stream_count=old_stream_count,
            old_stream_files=compact_report.moved_files,
            budget_warnings=budget_warnings,
            recommendation=recommendation,
        ),
        warnings,
    )


def _collect_lint_errors(lint_report: LintReport) -> list[str]:
    errors: list[str] = []
    if lint_report.broken_links:
        errors.append(
            f"Found {len(lint_report.broken_links)} broken wikilink(s) in public notes."
        )
    wi = lint_report.wiki_index
    if wi.has_drift:
        if not wi.index_exists and wi.wiki_page_count > 0:
            errors.append(
                f"Wiki index missing ({wi.index_path}) with {wi.wiki_page_count} wiki page(s)."
            )
        else:
            errors.append(
                f"Wiki index drift in {wi.index_path} "
                f"({len(wi.missing_from_index)} missing, {len(wi.stale_in_index)} stale)."
            )
    return errors


def run_doctor(
    config: VaultConfig,
    *,
    now: datetime | None = None,
    probe_python: bool = True,
) -> DoctorReport:
    """Run a comprehensive, strictly read-only end-to-end health audit on `config`."""
    warnings: list[str] = []

    config_audit, cfg_warnings = _audit_config(config)
    warnings.extend(cfg_warnings)

    hooks_audit, hook_warnings = _audit_hooks(config, probe_python=probe_python)
    warnings.extend(hook_warnings)

    search_audit, search_warnings = _audit_search_index(config, config_audit)
    warnings.extend(search_warnings)

    hygiene_audit, hygiene_warnings = _audit_memory_hygiene(config, now=now)
    warnings.extend(hygiene_warnings)

    lint_report = run_lint(config)
    tasks_audit = audit_tasks_readonly(config)

    errors: list[str] = []
    errors.extend(config_audit.issues)
    for hook in hooks_audit.values():
        errors.extend(hook.issues)
    errors.extend(search_audit.issues)
    errors.extend(hygiene_audit.issues)
    errors.extend(tasks_audit.issues)
    errors.extend(_collect_lint_errors(lint_report))

    return DoctorReport(
        lint=lint_report,
        config=config_audit,
        hooks=hooks_audit,
        search_index=search_audit,
        memory_hygiene=hygiene_audit,
        tasks=tasks_audit,
        warnings=tuple(dict.fromkeys(warnings)),
        errors=tuple(dict.fromkeys(errors)),
    )


def format_doctor_report(report: DoctorReport) -> str:
    """Render a concise, ASCII/UTF-8 safe diagnostic summary of a `DoctorReport`."""
    overall = "ISSUES FOUND" if report.has_issues else "OK"
    lines: list[str] = [
        f"Metis Doctor [{overall}]",
        f"Vault: {report.vault_root} ({report.scanned_files} public notes scanned)",
        "",
    ]

    # 1. Config & runtime state boundary
    cfg = report.config
    cfg_status = "ISSUES FOUND" if cfg.has_issues else "OK"
    lines.append(f"1. Config & State Boundary [{cfg_status}]")
    lines.append(
        f"   - config.toml: {'present' if cfg.config_exists else 'missing (using defaults)'} ({cfg.config_path})"
    )
    if cfg.runtime_state_outside_vault:
        lines.append(f"   - runtime_state_dir: {cfg.runtime_state_dir} (outside vault: yes)")
    else:
        lines.append(f"   - runtime_state_dir: INVALID (inside vault) - {cfg.runtime_state_dir}")
    if cfg.nested_git_repos:
        lines.append(
            f"   - nested_git_repos: {len(cfg.nested_git_repos)} warning(s) ({', '.join(cfg.nested_git_repos[:5])})"
        )
    if cfg.stream_ledgers:
        led = cfg.stream_ledgers
        shard_state = (
            f"on (device: {led.get('device')})" if led.get("shard_stream_by_device") else "off"
        )
        lines.append(
            f"   - stream_ledgers: {len(led.get('checkpoints', []))} checkpoint file(s), "
            f"{len(led.get('learnings', []))} learning file(s); shard_stream_by_device: {shard_state}"
        )

    # 2. Harness hooks
    any_hook_issues = any(h.has_issues for h in report.hooks.values())
    any_hook_installed = any(h.installed for h in report.hooks.values())
    if any_hook_issues:
        hook_status = "ISSUES FOUND"
    elif any_hook_installed:
        hook_status = "OK"
    else:
        hook_status = "NOT INSTALLED"
    lines.append(f"2. Harness Hooks [{hook_status}]")
    for name, hook in report.hooks.items():
        if not hook.file_exists:
            lines.append(f"   - {name}: not installed ({hook.config_path})")
        elif not hook.valid_json:
            invalid_label = "INVALID CONFIG" if name == "hermes" else "INVALID JSON"
            lines.append(f"   - {name}: {invalid_label} ({hook.config_path})")
        elif not hook.installed:
            lines.append(f"   - {name}: Metis hooks not installed ({hook.config_path})")
        else:
            py_state = (
                "ok"
                if hook.python_ok is True
                else ("FAILED" if hook.python_ok is False else "skipped")
            )
            events_str = ", ".join(hook.present_events) or "none"
            extra = f"; missing: {', '.join(hook.missing_events)}" if hook.missing_events else ""
            if name == "codex" and "features_hooks_enabled" in hook.details:
                flag_state = "enabled" if hook.details["features_hooks_enabled"] else "MISSING"
                extra += f"; features.hooks: {flag_state}"
            lines.append(
                f"   - {name}: installed (events: {events_str}; python import: {py_state}{extra})"
            )

    # 3. Search index & privacy audit
    si = report.search_index
    if si.privacy_leaks:
        si_status = "PRIVACY LEAK"
    elif si.has_issues:
        si_status = "UNREADABLE"
    elif not si.exists:
        si_status = "NOT BUILT"
    elif si.stale:
        si_status = "STALE"
    else:
        si_status = "OK"
    lines.append(f"3. Search Index (FTS5) [{si_status}]")
    if si.db_path:
        lines.append(f"   - db_path: {si.db_path}")
    if si.exists and si.readable:
        lines.append(
            f"   - documents: {si.indexed_documents}, fts_rows: {si.fts_rows}, "
            f"public_notes: {si.public_notes}"
        )
        lines.append(
            f"   - sync: missing={si.missing_from_index}, outdated={si.outdated_in_index}, "
            f"extra={si.extra_in_index}"
        )
        if si.privacy_leaks:
            lines.append(f"   - PRIVACY LEAKS ({len(si.privacy_leaks)}): {', '.join(si.privacy_leaks)}")

    # 4. Memory hygiene
    mh = report.memory_hygiene
    if mh.has_issues:
        mh_status = "ISSUES FOUND"
    elif mh.needs_compact:
        mh_status = "COMPACT RECOMMENDED"
    elif mh.budget_warnings:
        mh_status = "TRIM RECOMMENDED"
    else:
        mh_status = "OK"
    lines.append(f"4. Memory Hygiene [{mh_status}]")
    lines.append(f"   - archive_dir: {mh.archive_dir}")
    lines.append(
        f"   - mind_overflows: {len(mh.mind_overflows)}, old_stream_logs: {mh.old_stream_count}"
    )
    for overflow in mh.mind_overflows:
        lines.append(
            f"     * {overflow['file']}: {overflow['total_entries']} entries "
            f"({overflow['overflow_entries']} overflowing)"
        )
    if mh.budget_warnings:
        lines.append(f"   - budget_warnings: {len(mh.budget_warnings)}")
        for bw in mh.budget_warnings:
            reason = bw.get("reason")
            if reason == "max_chars":
                action = "compactable" if bw.get("compactable") else "single/unsplit (trim)"
                lines.append(
                    f"     * {bw['file']}: {bw['current_chars']}/{bw['max_chars']} chars ({action})"
                )
            elif reason == "session_start_budget":
                action = "compactable" if bw.get("compactable") else "trim"
                lines.append(
                    f"     * {bw['file']}: ~{bw['estimated_tokens']}/{bw['budget_tokens']} tokens "
                    f"vs SessionStart budget ({action})"
                )
            else:
                lines.append(f"     * {bw.get('file', '')}: {reason or 'budget'}")

    # 5. Lint & Proposals
    lr = report.lint
    lint_status = "ISSUES FOUND" if lr.has_issues else "OK"
    lines.append(f"5. Vault Lint & Proposals [{lint_status}]")
    lines.append(f"   - inbox pending: {lr.inbox_count}")
    for path in lr.inbox_pending:
        lines.append(f"     * {path}")
    lines.append(f"   - proposals awaiting approval: {lr.proposals_count}")
    for item in lr.proposals_pending:
        lines.append(f"     * {item}")
    lines.append(f"   - broken wikilinks: {len(lr.broken_links)}")
    for link in lr.broken_links:
        lines.append(f"     * {link.source}:{link.line} -> {link.raw}")
    if lr.historical_broken_links:
        lines.append(
            f"   - broken wikilinks in history: {len(lr.historical_broken_links)} "
            "(informational; append-only logs and archives)"
        )
    wi = lr.wiki_index
    if wi.disabled:
        lines.append("   - wiki index: disabled")
    elif not wi.index_exists and wi.wiki_page_count > 0:
        lines.append(
            f"   - wiki index: MISSING ({wi.index_path}; {wi.wiki_page_count} pages unindexed)"
        )
    elif wi.has_drift:
        lines.append(
            f"   - wiki index: DRIFT ({len(wi.missing_from_index)} missing, "
            f"{len(wi.stale_in_index)} stale in {wi.index_path})"
        )
    else:
        lines.append(f"   - wiki index: OK ({wi.wiki_page_count} pages indexed)")

    # 6. Tasks
    ta = report.tasks
    tasks_status = "ISSUES FOUND" if ta.has_issues else "OK"
    lines.append(f"6. Tasks [{tasks_status}]")
    if not ta.tasks_dir_exists and not ta.has_issues:
        lines.append("   - tasks directory: not created yet (on-demand)")
    else:
        lines.append(
            f"   - public tasks: {ta.total_public_tasks} "
            f"(malformed: {len(ta.malformed_files)}, duplicate ids: {len(ta.duplicate_ids)}, "
            f"broken strict evidence: {len(ta.broken_strict_tasks)})"
        )

    if report.warnings:
        lines.append("")
        lines.append("Warnings:")
        for warn in report.warnings:
            lines.append(f"  - {warn}")

    if report.errors:
        lines.append("")
        lines.append("Errors:")
        for err in report.errors:
            lines.append(f"  - {err}")

    recommendations: list[str] = []
    if si.privacy_leaks or (si.exists and not si.readable):
        recommendations.append("Run 'metis index --rebuild' to rebuild a clean FTS5 index.")
    elif (not si.exists and cfg.runtime_state_outside_vault) or si.stale:
        recommendations.append("Run 'metis index' to build or synchronize the FTS5 index.")
    if (not any_hook_installed and not any_hook_issues) or any_hook_issues:
        recommendations.append("Run 'metis setup' to install or repair harness hooks.")
    if mh.recommendation:
        recommendations.append(mh.recommendation)
    if lr.proposals_count > 0:
        recommendations.append("Run 'metis proposals list' to review pending proposals.")

    if recommendations:
        lines.append("")
        lines.append("Recommendations:")
        for rec in recommendations:
            lines.append(f"  - {rec}")

    return "\n".join(lines)
