"""Non-destructive in-place vault upgrades (`metis upgrade`).

Brings an existing Metis vault's scaffolding up to the current engine version
without touching user notes or custom configuration values:

1. **`config.toml` schema sync:** appends missing sections/keys with the value
   currently in effect (so behavior never changes) plus a short comment, and
   never rewrites an existing line. A missing `config.toml` is generated from
   the discovered vault layout.
2. **Starter files:** creates core `mind/` files and `AGENTS.md` / `CLAUDE.md`
   only when they are absent.
3. **Hook adapter refresh:** re-renders Metis hook entries for adapters that are
   already installed (or explicitly requested) and keeps every non-Metis hook.
4. **Optional guide refresh (`refresh_guides=True`):** archives the previous
   `AGENTS.md` / `CLAUDE.md` as `<paths.archive>/guides-backup-<stamp>/<name>.bak`
   before rewriting them from the current template.
5. **Index & audit:** syncs the out-of-vault FTS5 index and runs `metis doctor`.

With `dry_run=True` every action is planned but ZERO bytes are written to the
vault, its hook files, or SQLite.
"""

from __future__ import annotations

import json
import re
import sqlite3
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from metis import _io
from metis.adapters import INSTALLABLE_ADAPTERS, default_python_command, get_adapter_events
from metis.adapters.antigravity import merge_antigravity_hooks_config
from metis.adapters.claude import merge_claude_settings_config
from metis.adapters.codex import (
    _parse_table_header_name,
    _scan_toml_line,
    ensure_codex_config_toml,
    merge_codex_hooks_config,
)
from metis.adapters.hermes import (
    HERMES_HOOK_NAME,
    HERMES_SKILL_NAME,
    build_hermes_hook_handler,
    build_hermes_hook_manifest,
    build_hermes_skill_markdown,
)
from metis.bridge import outdated_bridge_warnings
from metis.config import (
    CONFIG_FILENAME,
    ConfigError,
    VaultConfig,
    _toml_quote,
    build_config_from_raw,
    load_config,
    render_default_config_toml,
)
from metis.doctor import _audit_hooks, run_doctor
from metis.onboarding import (
    METIS_BLOCK_END,
    METIS_BLOCK_START,
    OnboardingAnswers,
    _guard_safe_target_file,
    _render_starter_files,
    discover_vault_layout,
    merge_marked_metis_block,
    render_vault_agents_markdown,
    render_vault_claude_markdown,
)
from metis.search import index_vault

GUIDE_BACKUP_PREFIX = "guides-backup-"
# Guides are system instructions, not knowledge notes: a `.md` backup would be indexed into
# search / PreInvocation context and linted (old broken links would fail `metis doctor`).
GUIDE_BACKUP_SUFFIX = ".bak"
_GUIDE_FILES: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md")


# --- config.toml schema -------------------------------------------------------------------

@dataclass(frozen=True)
class _SchemaKey:
    section: str
    key: str
    comment: str
    value: Callable[[VaultConfig], Any]


# Ordered like `render_default_config_toml`. Values come from the config loaded from the
# *original* text, so a missing key is injected with the value already in effect.
# `proposals.protected_files` and `compact.archive_dir` are deliberately absent: when
# omitted they are dynamic defaults that follow `paths.mind` / `mind_files.*`, and pinning
# them would change future behavior (and is validated more strictly than the default).
_SCHEMA: tuple[_SchemaKey, ...] = (
    _SchemaKey("vault", "name", "Display name of this vault.", lambda c: c.vault_name),
    _SchemaKey("vault", "language", "Primary conversation language (e.g. en, tr).", lambda c: c.language),
    _SchemaKey("assistant", "name", "Optional assistant partner name.", lambda c: c.assistant_name),
    *(
        _SchemaKey("paths", slot, f"Vault-relative '{slot}' directory.", (lambda s: lambda c: getattr(c.paths, s))(slot))
        for slot in ("mind", "stream", "wiki", "tasks", "inbox", "projects", "areas", "archive", "private")
    ),
    *(
        _SchemaKey("mind_files", name, f"File name of the '{name}' mind file.", (lambda s: lambda c: getattr(c.mind_files, s))(name))
        for name in ("profile", "memory", "decisions", "state", "proposals", "rules", "handoff")
    ),
    _SchemaKey("wiki_files", "index", 'Wiki catalog file (set "" to disable index checks).', lambda c: c.wiki_files.index),
    _SchemaKey("privacy", "exclude_paths", "Extra vault-relative paths excluded from hooks, search, lint, and distillation.", lambda c: list(c.privacy.exclude_paths)),
    _SchemaKey("privacy", "private_visibility_values", "Frontmatter visibility values treated as private.", lambda c: list(c.privacy.private_visibility_values)),
    _SchemaKey("retrieval", "max_tokens", "SessionStart / search token budget.", lambda c: c.retrieval.max_tokens),
    _SchemaKey("retrieval", "pre_invocation_max_tokens", "Per-prompt context token budget.", lambda c: c.retrieval.pre_invocation_max_tokens),
    _SchemaKey("session_start", "rules_weight", "SessionStart budget weight for rules.", lambda c: c.session_start.rules_weight),
    _SchemaKey("session_start", "handoff_weight", "SessionStart budget weight for handoff cards.", lambda c: c.session_start.handoff_weight),
    _SchemaKey("session_start", "state_weight", "SessionStart budget weight for active state.", lambda c: c.session_start.state_weight),
    _SchemaKey("session_start", "memory_weight", "SessionStart budget weight for long-term memory.", lambda c: c.session_start.memory_weight),
    _SchemaKey("session_start", "profile_weight", "SessionStart budget weight for the user profile.", lambda c: c.session_start.profile_weight),
    _SchemaKey("compact", "state_max_entries", "Entries kept in state.md before archiving.", lambda c: c.compact.state_max_entries),
    _SchemaKey("compact", "handoff_max_entries", "Cards kept in handoff.md before archiving.", lambda c: c.compact.handoff_max_entries),
    _SchemaKey("compact", "memory_max_entries", "Entries kept in memory.md before archiving.", lambda c: c.compact.memory_max_entries),
    _SchemaKey("compact", "decisions_max_entries", "Entries kept in decisions.md before archiving.", lambda c: c.compact.decisions_max_entries),
    _SchemaKey("compact", "state_max_chars", "Character cap for state.md (0 = disabled).", lambda c: c.compact.state_max_chars),
    _SchemaKey("compact", "handoff_max_chars", "Character cap for handoff.md (0 = disabled).", lambda c: c.compact.handoff_max_chars),
    _SchemaKey("compact", "memory_max_chars", "Character cap for memory.md (0 = disabled).", lambda c: c.compact.memory_max_chars),
    _SchemaKey("compact", "decisions_max_chars", "Character cap for decisions.md (0 = disabled).", lambda c: c.compact.decisions_max_chars),
    _SchemaKey("compact", "stream_keep_days", "Days of stream/ logs kept before archiving.", lambda c: c.compact.stream_keep_days),
    _SchemaKey("verify", "stale_days", "Days before handoff/state entries count as stale.", lambda c: c.verify.stale_days),
    _SchemaKey("hooks", "stream_trace", "Opt-in per-turn Stop trace into stream/.", lambda c: c.hooks.stream_trace),
    _SchemaKey("hooks", "require_checkpoint_on_edit", "Stop hook asks for a checkpoint after vault edits.", lambda c: c.hooks.require_checkpoint_on_edit),
    _SchemaKey(
        "hooks",
        "shard_stream_by_device",
        "Multi-device sync: write checkpoints/learnings to stream/<ledger>.<device>.jsonl.",
        lambda c: c.hooks.shard_stream_by_device,
    ),
)


def _toml_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        text = f"{value:.2f}"
        return text if float(text) == value else repr(value)
    if isinstance(value, str):
        return _toml_quote(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_literal(item) for item in value) + "]"
    raise TypeError(f"Unsupported TOML value: {value!r}")


@dataclass(frozen=True)
class ConfigSyncPlan:
    """Planned `config.toml` change (`created`, `updated`, `unchanged`, or `skipped`)."""

    action: str
    added_sections: tuple[str, ...] = ()
    added_keys: tuple[str, ...] = ()
    new_text: str | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "added_sections": list(self.added_sections),
            "added_keys": list(self.added_keys),
            "warnings": list(self.warnings),
        }


def _section_layout(lines: list[str]) -> tuple[dict[str, tuple[int, int]], set[str]]:
    """Map top-level `[table]` headers to `(header_idx, end_idx)`; also return dotted/other names."""
    headers: list[tuple[str, int]] = []
    multiline: str | None = None
    brackets = 0
    braces = 0
    for idx, line in enumerate(lines):
        at_start = multiline is None and brackets == 0 and braces == 0
        code, _comment, multiline, brackets, braces = _scan_toml_line(line, multiline, brackets, braces)
        if at_start:
            name = _parse_table_header_name(code)
            if name is not None:
                headers.append((name, idx))
                # A header line never leaves nesting open.
                brackets = 0
                braces = 0
    spans: dict[str, tuple[int, int]] = {}
    other: set[str] = set()
    for pos, (name, idx) in enumerate(headers):
        end = headers[pos + 1][1] if pos + 1 < len(headers) else len(lines)
        if name.startswith("[[") or "." in name or name in spans:
            other.add(name)
            continue
        spans[name] = (idx, end)
    return spans, other


def _insertion_index(lines: list[str], start: int, end: int) -> int:
    """Index right after the last key/value (or header) line in `lines[start:end]`."""
    last = start
    for idx in range(start, end):
        stripped = lines[idx].strip()
        if stripped and not stripped.startswith("#"):
            last = idx
    return last + 1


_LINE_RE = re.compile(r"[^\n]*\n|[^\n]+$")
_BOM = "\ufeff"


def _skipped(warnings: list[str], reason: str) -> ConfigSyncPlan:
    return ConfigSyncPlan(action="skipped", warnings=(*warnings, f"{reason}; config.toml left untouched."))


def plan_config_sync(vault_root: str | Path, existing_text: str) -> ConfigSyncPlan:
    """Plan an append-only schema sync for an existing `config.toml` (pure, no I/O).

    Every original line is kept byte-for-byte (including its own line ending); only new
    lines are inserted. The candidate must load through the real config validator and
    resolve to exactly the same `VaultConfig` as before, otherwise nothing is planned.
    """
    has_bom = existing_text.startswith(_BOM)
    clean = existing_text[1:] if has_bom else existing_text
    warnings: list[str] = []
    try:
        parsed = tomllib.loads(clean)
    except tomllib.TOMLDecodeError as exc:
        return _skipped(warnings, f"config.toml is not valid TOML ({exc})")
    try:
        before = build_config_from_raw(vault_root, parsed)
    except ConfigError as exc:
        return _skipped(warnings, f"config.toml does not validate ({exc})")

    missing: dict[str, list[_SchemaKey]] = {}
    for spec in _SCHEMA:
        table = parsed.get(spec.section)
        if table is not None and not isinstance(table, dict):
            continue
        if spec.key not in (table or {}):
            missing.setdefault(spec.section, []).append(spec)
    if not missing:
        return ConfigSyncPlan(action="unchanged")

    raw_lines = _LINE_RE.findall(clean)
    content = [line.rstrip("\r\n") for line in raw_lines]
    crlf = sum(1 for line in raw_lines if line.endswith("\r\n"))
    lf = sum(1 for line in raw_lines if line.endswith("\n")) - crlf
    newline = "\r\n" if crlf > lf else "\n"
    spans, other = _section_layout(content)

    inserts: list[tuple[int, list[str]]] = []
    appended_blocks: list[list[str]] = []
    added_sections: list[str] = []
    added_keys: list[str] = []
    for section, specs in missing.items():
        rendered: list[str] = []
        for spec in specs:
            rendered.append(f"# {spec.comment}")
            rendered.append(f"{spec.key} = {_toml_literal(spec.value(before))}")
        if section in spans:
            start_idx, end_idx = spans[section]
            inserts.append((_insertion_index(content, start_idx, end_idx), rendered))
        elif section in parsed or any(name.split(".", 1)[0] == section for name in other):
            # Defined via dotted keys / inline table / sub-tables: appending a header would be invalid.
            warnings.append(
                f"Section [{section}] is not a plain table; add {', '.join(s.key for s in specs)} manually."
            )
            continue
        else:
            appended_blocks.append([f"[{section}]", *rendered])
            added_sections.append(section)
        added_keys.extend(f"{section}.{spec.key}" for spec in specs)

    if not added_keys:
        return ConfigSyncPlan(action="unchanged", warnings=tuple(warnings))

    out = list(raw_lines)
    for idx, block in sorted(inserts, key=lambda item: item[0], reverse=True):
        if idx > 0 and not out[idx - 1].endswith("\n"):
            out[idx - 1] += newline
        out[idx:idx] = [line + newline for line in block]
    for block in appended_blocks:
        if out and not out[-1].endswith("\n"):
            out[-1] += newline
        out.extend([newline, *(line + newline for line in block)])
    result = "".join(out)

    # Fail-safe: parse + validate the candidate and require identical effective config.
    try:
        reparsed = tomllib.loads(result)
    except tomllib.TOMLDecodeError as exc:
        return _skipped(warnings, f"Schema sync would produce invalid TOML ({exc})")
    try:
        after = build_config_from_raw(vault_root, reparsed)
    except ConfigError as exc:
        return _skipped(warnings, f"Schema sync would produce an invalid config ({exc})")
    if after != before:
        return _skipped(warnings, "Schema sync would change effective settings")

    return ConfigSyncPlan(
        action="updated",
        added_sections=tuple(added_sections),
        added_keys=tuple(added_keys),
        new_text=(_BOM + result) if has_bom else result,
        warnings=tuple(warnings),
    )


# --- Hook adapters ------------------------------------------------------------------------

@dataclass(frozen=True)
class HookRefreshPlan:
    """Planned refresh of one harness adapter's Metis hook entries."""

    adapter: str
    source: str  # "detected" or "explicit"
    python_cmd: str
    events: tuple[str, ...]
    files: dict[str, str | None] = field(default_factory=dict)  # rel path -> new text (None = unchanged)
    error: str | None = None

    @property
    def changed_files(self) -> tuple[str, ...]:
        return tuple(rel for rel, text in self.files.items() if text is not None)

    @property
    def action(self) -> str:
        if self.error:
            return "skipped"
        return "updated" if self.changed_files else "unchanged"

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "source": self.source,
            "action": self.action,
            "python_cmd": self.python_cmd,
            "events": list(self.events),
            "files": list(self.files),
            "changed_files": list(self.changed_files),
            "error": self.error,
        }


def _read_text(path: Path) -> str | None:
    if not path.exists():
        return None
    if path.is_dir():
        raise ValueError(f"Expected a file but found a directory: {path}")
    return path.read_bytes().decode("utf-8-sig")


def _strict_json(path: Path, text: str | None) -> dict[str, Any]:
    if text is None:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Refusing to modify invalid JSON in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Refusing to modify {path}: root value must be a JSON object.")
    return parsed


def _render_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _desired_adapter_files(root: Path, adapter: str, python_cmd: str) -> dict[Path, str]:
    """Render the target content of every file the adapter owns (pure apart from reads)."""
    if adapter == "antigravity":
        path = root / ".agents" / "hooks.json"
        merged = merge_antigravity_hooks_config(_strict_json(path, _read_text(path)), python_cmd=python_cmd)
        return {path: _render_json(merged)}
    if adapter == "claude":
        path = root / ".claude" / "settings.json"
        merged = merge_claude_settings_config(_strict_json(path, _read_text(path)), python_cmd=python_cmd)
        return {path: _render_json(merged)}
    if adapter == "codex":
        hooks_path = root / ".codex" / "hooks.json"
        config_path = root / ".codex" / "config.toml"
        merged = merge_codex_hooks_config(_strict_json(hooks_path, _read_text(hooks_path)), python_cmd=python_cmd)
        toml_text = _read_text(config_path)
        if toml_text is not None:
            try:
                features = tomllib.loads(toml_text).get("features")
            except tomllib.TOMLDecodeError as exc:
                raise ValueError(f"Refusing to modify invalid TOML in {config_path}: {exc}") from exc
            if isinstance(features, dict) and features.get("hooks") is False:
                raise ValueError(
                    f"{config_path} explicitly disables Codex hooks ([features] hooks = false); "
                    "Metis will not re-enable them."
                )
        return {hooks_path: _render_json(merged), config_path: ensure_codex_config_toml(toml_text)}
    if adapter == "hermes":
        skill = root / ".hermes" / "skills" / HERMES_SKILL_NAME / "SKILL.md"
        hook_dir = root / ".hermes" / "hooks" / HERMES_HOOK_NAME
        return {
            skill: build_hermes_skill_markdown(python_cmd=python_cmd),
            hook_dir / "HOOK.yaml": build_hermes_hook_manifest(),
            hook_dir / "handler.py": build_hermes_hook_handler(vault_root=root, python_cmd=python_cmd),
        }
    raise ValueError(f"Unsupported hook adapter: {adapter!r}")


_BRIDGED_RE = re.compile(r"metis hook\b[^\n]*?--bridged")
_ADAPTER_FILES: dict[str, Callable[[Path], tuple[Path, ...]]] = {
    "antigravity": lambda root: (root / ".agents" / "hooks.json",),
    "claude": lambda root: (root / ".claude" / "settings.json",),
    "codex": lambda root: (root / ".codex" / "hooks.json",),
    "hermes": lambda root: (),
}


def _detected_python(audit: Any) -> str | None:
    for cmd in getattr(audit, "python_commands", ()) or ():
        if isinstance(cmd, str) and cmd.strip() and cmd != "__direct_metis__":
            return cmd.strip()
    return None


def plan_hook_refresh(
    cfg: VaultConfig,
    *,
    adapters: tuple[str, ...] | None = None,
    python_cmd: str | None = None,
) -> tuple[list[HookRefreshPlan], list[str]]:
    """Plan Metis hook refreshes for installed (or explicitly requested) adapters."""
    root = cfg.vault_root.resolve()
    audits, _ = _audit_hooks(cfg, probe_python=False)
    warnings: list[str] = []
    if adapters is None:
        selected = tuple(name for name in INSTALLABLE_ADAPTERS if audits.get(name) and audits[name].installed)
        source = "detected"
        for name, audit in audits.items():
            if not audit.installed and audit.file_exists and audit.issues:
                warnings.append(
                    f"{name}: hook file exists but could not be audited ({audit.issues[0]}); not refreshed."
                )
    else:
        selected = tuple(dict.fromkeys(adapters))
        source = "explicit"

    plans: list[HookRefreshPlan] = []
    explicit_py = python_cmd.strip() if isinstance(python_cmd, str) and python_cmd.strip() else None
    for adapter in selected:
        resolved_py = explicit_py or _detected_python(audits.get(adapter)) or default_python_command()
        events = tuple(get_adapter_events(adapter))
        try:
            for path in _ADAPTER_FILES[adapter](root):
                existing = _read_text(path)
                if existing and _BRIDGED_RE.search(existing):
                    raise ValueError(
                        f"{path} contains 'metis bridge' hook entries (--bridged); this folder looks like a "
                        "bridged code repository, not a vault. Refusing to touch it."
                    )
            desired = _desired_adapter_files(root, adapter, resolved_py)
            files: dict[str, str | None] = {}
            for path, text in desired.items():
                rel = _guard_safe_target_file(path, root)
                files[rel] = None if _read_text(path) == text else text
            plans.append(HookRefreshPlan(adapter, source, resolved_py, events, files))
        except (ValueError, OSError, UnicodeDecodeError) as exc:
            plans.append(HookRefreshPlan(adapter, source, resolved_py, events, {}, error=str(exc)))
    return plans, warnings


# --- Guides (AGENTS.md / CLAUDE.md) -------------------------------------------------------

@dataclass(frozen=True)
class GuidePlan:
    """Planned action for one vault guide file."""

    file: str
    status: str  # created | unchanged | update-available | refreshed | skipped
    mode: str = ""  # full | marked-block
    new_text: str | None = None
    backup_path: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "status": self.status,
            "mode": self.mode,
            "backup_path": self.backup_path,
            "error": self.error,
        }


def _has_metis_markers(text: str) -> bool:
    lines = {line.strip() for line in text.splitlines()}
    return METIS_BLOCK_START in lines or METIS_BLOCK_END in lines


def _plan_guide(root: Path, name: str, template_text: str, *, refresh: bool) -> GuidePlan:
    path = root / name
    _guard_safe_target_file(path, root)
    current = _read_text(path)
    if current is None:
        return GuidePlan(name, "created", "full", template_text)

    if name == "CLAUDE.md" or _has_metis_markers(current):
        try:
            merged, action = merge_marked_metis_block(current, template_text, filename=name)
        except ValueError as exc:
            return GuidePlan(name, "skipped", "marked-block", error=str(exc))
        mode = "marked-block"
        target = None if action == "unchanged" else merged
    else:
        mode = "full"
        same = current.replace("\r\n", "\n").strip() == template_text.replace("\r\n", "\n").strip()
        target = None if same else template_text

    if target is None:
        return GuidePlan(name, "unchanged", mode)
    if not refresh:
        return GuidePlan(name, "update-available", mode)
    return GuidePlan(name, "refreshed", mode, target)


# --- Report ------------------------------------------------------------------------------

@dataclass(frozen=True)
class UpgradeReport:
    """Structured result of `metis upgrade` (live or dry-run)."""

    vault_root: str
    dry_run: bool
    refresh_guides: bool
    config: ConfigSyncPlan
    created_files: tuple[str, ...]
    hooks: tuple[HookRefreshPlan, ...]
    guides: tuple[GuidePlan, ...]
    guides_backup_dir: str | None
    index: dict[str, Any]
    doctor: dict[str, Any]
    warnings: tuple[str, ...] = ()

    @property
    def planned_files(self) -> tuple[str, ...]:
        files: list[str] = []
        if self.config.action in ("created", "updated"):
            files.append(CONFIG_FILENAME)
        files.extend(self.created_files)
        for plan in self.hooks:
            files.extend(plan.changed_files)
        for guide in self.guides:
            if guide.new_text is not None:
                files.append(guide.file)
        return tuple(files)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vault_root": self.vault_root,
            "dry_run": self.dry_run,
            "refresh_guides": self.refresh_guides,
            "config": self.config.to_dict(),
            "created_files": list(self.created_files),
            "hooks": [plan.to_dict() for plan in self.hooks],
            "guides": [guide.to_dict() for guide in self.guides],
            "guides_backup_dir": self.guides_backup_dir,
            "planned_files": list(self.planned_files),
            "written_files": [] if self.dry_run else list(self.planned_files),
            "index": dict(self.index),
            "doctor": dict(self.doctor),
            "warnings": list(self.warnings),
        }


def _doctor_summary(cfg: VaultConfig, *, probe_python: bool) -> dict[str, Any]:
    report = run_doctor(cfg, probe_python=probe_python)
    return {
        "ok": not report.has_issues,
        "errors": list(report.errors),
        "warnings": list(report.warnings),
    }


def upgrade_vault(
    vault_root: str | Path,
    *,
    adapters: tuple[str, ...] | None = None,
    python_cmd: str | None = None,
    refresh_guides: bool = False,
    dry_run: bool = False,
    probe_python: bool = True,
    now: datetime | None = None,
) -> UpgradeReport:
    """Upgrade an existing vault's scaffolding in place without losing user data.

    `adapters=None` refreshes only adapters already installed in the vault.
    With `dry_run=True` nothing is written to disk or SQLite.
    """
    root = Path(vault_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Vault root does not exist or is not a directory: {root}")
    warnings: list[str] = []
    config_path = root / CONFIG_FILENAME
    _guard_safe_target_file(config_path, root)

    # ---- Plan phase: nothing below writes until every plan succeeded. ----
    if config_path.is_file():
        cfg = load_config(root, require_file=True)
        plan = plan_config_sync(root, config_path.read_bytes().decode("utf-8"))
    else:
        discovery = discover_vault_layout(root)
        vault_name = root.name or "MyBrain"
        text = render_default_config_toml(vault_name=vault_name, paths=discovery.suggested_paths)
        plan = ConfigSyncPlan(action="created", new_text=text)
        # Same values the rendered file loads, resolved purely in memory.
        cfg = build_config_from_raw(root, tomllib.loads(text))
    warnings.extend(plan.warnings)
    # The schema sync never changes effective settings, so `cfg` is valid for every plan.

    starter_writes: list[tuple[Path, str]] = []
    for path, content in _render_starter_files(cfg, OnboardingAnswers(vault_name=cfg.vault_name)).items():
        if path.name in _GUIDE_FILES and path.parent == root:
            continue
        _guard_safe_target_file(path, root)
        if not path.exists():
            starter_writes.append((path, content))
    created = [path.relative_to(root).as_posix() for path, _ in starter_writes]

    templates = {
        "AGENTS.md": render_vault_agents_markdown(cfg),
        "CLAUDE.md": render_vault_claude_markdown(),
    }
    guides = [_plan_guide(root, name, templates[name], refresh=refresh_guides) for name in _GUIDE_FILES]
    for guide in guides:
        if guide.status == "skipped":
            warnings.append(f"{guide.file}: {guide.error} Left untouched; fix the markers by hand.")
    backup_dir: Path | None = None
    if any(g.status == "refreshed" for g in guides):
        stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
        backup_dir = cfg.archive_dir / f"{GUIDE_BACKUP_PREFIX}{stamp}"
        suffix = 1
        while backup_dir.exists():
            backup_dir = cfg.archive_dir / f"{GUIDE_BACKUP_PREFIX}{stamp}-{suffix}"
            suffix += 1
        guides = [
            GuidePlan(
                g.file,
                g.status,
                g.mode,
                g.new_text,
                (backup_dir / f"{g.file}{GUIDE_BACKUP_SUFFIX}").relative_to(root).as_posix(),
            )
            if g.status == "refreshed"
            else g
            for g in guides
        ]

    hook_plans, hook_warnings = plan_hook_refresh(cfg, adapters=adapters, python_cmd=python_cmd)
    warnings.extend(hook_warnings)
    for hook in hook_plans:
        if hook.error:
            warnings.append(f"{hook.adapter}: {hook.error}")
    if not hook_plans and adapters is None:
        warnings.append(
            "No installed hook adapters detected; run 'metis upgrade --adapter <client>' or 'metis setup' to install one."
        )

    # Bridged repositories live outside the vault, so they are reported but never written.
    warnings.extend(outdated_bridge_warnings(cfg))

    # ---- Write phase. ----
    if not dry_run:
        if plan.action in ("created", "updated") and plan.new_text is not None:
            _io.atomic_write_text(config_path, plan.new_text)
            cfg = load_config(root, require_file=True)
        for path, content in starter_writes:
            _io.atomic_create_bytes(path, content.encode("utf-8"))
        for guide in guides:
            if guide.new_text is None:
                continue
            path = root / guide.file
            if guide.backup_path:
                # Byte-exact backup first; the guide is rewritten only after the backup exists.
                _io.atomic_create_bytes(root / guide.backup_path, path.read_bytes())
            if guide.status == "created":
                _io.atomic_create_bytes(path, guide.new_text.encode("utf-8"))
            else:
                _io.atomic_write_text(path, guide.new_text)
        for hook in hook_plans:
            if hook.error:
                continue
            for rel, text in hook.files.items():
                if text is not None:
                    _io.atomic_write_text(root / rel, text)

    # 5. Index & audit.
    index: dict[str, Any]
    if dry_run:
        index = {"status": "planned"}
    else:
        try:
            stats = index_vault(cfg)
            index = {"status": "synced", **stats.to_dict()}
        except (PermissionError, OSError, sqlite3.Error, ConfigError) as exc:
            index = {"status": "skipped", "reason": str(exc)}
            warnings.append(
                f"Could not sync the search index ({exc}). It will auto-build on the "
                f"next SessionStart hook, or run 'metis index --vault {root}' from your terminal."
            )

    if dry_run and plan.action == "created":
        doctor = {"ok": None, "errors": [], "warnings": ["Doctor skipped: config.toml does not exist yet."]}
    else:
        try:
            doctor = _doctor_summary(cfg, probe_python=probe_python)
        except (ConfigError, ValueError, OSError, sqlite3.Error) as exc:
            doctor = {"ok": False, "errors": [f"Doctor failed: {exc}"], "warnings": []}

    return UpgradeReport(
        vault_root=str(root),
        dry_run=dry_run,
        refresh_guides=refresh_guides,
        config=plan,
        created_files=tuple(created),
        hooks=tuple(hook_plans),
        guides=tuple(guides),
        guides_backup_dir=backup_dir.relative_to(root).as_posix() if backup_dir else None,
        index=index,
        doctor=doctor,
        warnings=tuple(dict.fromkeys(warnings)),
    )


def format_upgrade_report(report: UpgradeReport) -> str:
    """Human-readable summary of `metis upgrade`."""
    would = report.dry_run
    lines: list[str] = []
    if would:
        lines.append(f"[DRY RUN — no files were written] Metis Vault Upgrade -> {report.vault_root}")
    else:
        lines.append(f"Upgraded Metis vault at {report.vault_root}")

    cfg = report.config
    if cfg.action == "created":
        lines.append(f"config.toml: {'would create' if would else 'created'} from discovered layout")
    elif cfg.action == "updated":
        verb = "would add" if would else "added"
        lines.append(f"config.toml: {verb} {len(cfg.added_keys)} missing key(s): {', '.join(cfg.added_keys)}")
    elif cfg.action == "skipped":
        lines.append("config.toml: left untouched (see warnings)")
    else:
        lines.append("config.toml: up to date")

    if report.created_files:
        verb = "would create" if would else "created"
        lines.append(f"Starter files: {verb} {', '.join(report.created_files)}")

    if report.hooks:
        for hook in report.hooks:
            if hook.action == "updated":
                verb = "would refresh" if would else "refreshed"
                detail = f"{verb} {', '.join(hook.changed_files)}"
            elif hook.action == "unchanged":
                detail = "up to date"
            else:
                detail = "skipped (see warnings)"
            lines.append(f"Hooks [{hook.adapter}, {hook.source}]: {detail} — events: {', '.join(hook.events)}")
    else:
        lines.append("Hooks: no installed adapters detected")

    for guide in report.guides:
        if guide.status == "created":
            text = "would create" if would else "created"
        elif guide.status == "refreshed":
            verb = "would refresh" if would else "refreshed"
            text = f"{verb} ({guide.mode}); previous copy -> {guide.backup_path}"
        elif guide.status == "skipped":
            text = "left untouched (malformed Metis markers; see warnings)"
        elif guide.status == "update-available":
            text = "template update available (run with --refresh-guides; a backup is archived first)"
        else:
            text = "up to date"
        lines.append(f"{guide.file}: {text}")

    idx = report.index
    if idx.get("status") == "synced":
        lines.append(
            f"Index: synced {idx.get('total_indexed', 0)} notes "
            f"(+{idx.get('added', 0)} ~{idx.get('updated', 0)} -{idx.get('removed', 0)})"
        )
    elif idx.get("status") == "planned":
        lines.append("Index: would sync out-of-vault FTS5 index")
    else:
        lines.append("Index: skipped (see warnings)")

    doc = report.doctor
    if doc.get("ok") is None:
        lines.append("Doctor: skipped")
    else:
        state = "OK" if doc.get("ok") else "ISSUES FOUND"
        prefix = "Doctor (current state)" if would else "Doctor"
        lines.append(
            f"{prefix}: {state} — {len(doc.get('errors', []))} error(s), {len(doc.get('warnings', []))} warning(s)"
        )
        for err in doc.get("errors", []):
            lines.append(f"  - {err}")
    return "\n".join(lines)


__all__ = [
    "GUIDE_BACKUP_PREFIX",
    "GUIDE_BACKUP_SUFFIX",
    "ConfigSyncPlan",
    "GuidePlan",
    "HookRefreshPlan",
    "UpgradeReport",
    "format_upgrade_report",
    "plan_config_sync",
    "plan_hook_refresh",
    "upgrade_vault",
]
