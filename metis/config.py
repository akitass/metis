"""Vault configuration schema, loader, and cross-platform path resolution.

All vault directory and core file paths are resolved dynamically from the
vault's `config.toml` (falling back to the default schema when fields are
omitted). Runtime state (such as SQLite FTS5 indices and caches) is always
stored outside the vault directory.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import socket
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_FILENAME = "config.toml"
STATE_DIR_ENV_VAR = "METIS_STATE_DIR"
DEVICE_ID_ENV_VAR = "METIS_DEVICE_ID"

DEFAULT_VAULT_NAME = "MyBrain"
DEFAULT_LANGUAGE = "en"
DEFAULT_ASSISTANT_NAME = ""
DEFAULT_MAX_TOKENS = 2000
DEFAULT_PRE_INVOCATION_MAX_TOKENS = 800
DEFAULT_STATE_MAX_ENTRIES = 20
DEFAULT_HANDOFF_MAX_ENTRIES = 10
DEFAULT_MEMORY_MAX_ENTRIES = 50
DEFAULT_DECISIONS_MAX_ENTRIES = 50
DEFAULT_HANDOFF_MAX_CHARS = 3200
DEFAULT_STATE_MAX_CHARS = 3200
DEFAULT_MEMORY_MAX_CHARS = 4000
DEFAULT_DECISIONS_MAX_CHARS = 8000
DEFAULT_STREAM_KEEP_DAYS = 14
DEFAULT_COMPACT_ARCHIVE_DIR = ""
DEFAULT_COMPACT_ARCHIVE_SUBDIR = "compacted"
DEFAULT_CHECKPOINTS_FILENAME = "checkpoints.jsonl"
DEFAULT_LEARNINGS_FILENAME = "learnings.jsonl"
DEFAULT_VERIFY_STALE_DAYS = 14
DEFAULT_STREAM_TRACE = False
DEFAULT_REQUIRE_CHECKPOINT_ON_EDIT = True
DEFAULT_SHARD_STREAM_BY_DEVICE = False

DEFAULT_SESSION_START_RULES_WEIGHT = 0.20
DEFAULT_SESSION_START_HANDOFF_WEIGHT = 0.20
DEFAULT_SESSION_START_STATE_WEIGHT = 0.20
DEFAULT_SESSION_START_MEMORY_WEIGHT = 0.25
DEFAULT_SESSION_START_PROFILE_WEIGHT = 0.15


class ConfigError(ValueError):
    """Raised when `config.toml` is malformed or violates safety invariants."""


@dataclass(frozen=True)
class VaultPaths:
    """Relative directory paths inside the vault."""

    mind: str = "mind"
    stream: str = "stream"
    wiki: str = "wiki"
    tasks: str = "tasks"
    inbox: str = "01-inbox"
    projects: str = "02-projects"
    areas: str = "03-areas"
    archive: str = "04-archive"
    private: str = "private"


@dataclass(frozen=True)
class MindFiles:
    """Filenames inside the configured `mind` directory."""

    profile: str = "profile.md"
    memory: str = "memory.md"
    decisions: str = "decisions.md"
    state: str = "state.md"
    proposals: str = "proposals.md"
    rules: str = "rules.md"
    handoff: str = "handoff.md"


@dataclass(frozen=True)
class WikiFiles:
    """Filenames inside the configured `wiki` directory."""

    index: str = "index.md"


@dataclass(frozen=True)
class PrivacyConfig:
    """Privacy hard-boundary configuration."""

    exclude_paths: tuple[str, ...] = ()
    private_visibility_values: tuple[str, ...] = ("private",)


@dataclass(frozen=True)
class ProposalsConfig:
    """Approval-gate configuration for `mind/proposals.md`."""

    protected_files: tuple[str, ...] | None = None


@dataclass(frozen=True)
class RetrievalConfig:
    """Local search and token budget configuration."""

    max_tokens: int = DEFAULT_MAX_TOKENS
    pre_invocation_max_tokens: int = DEFAULT_PRE_INVOCATION_MAX_TOKENS


@dataclass(frozen=True)
class SessionStartConfig:
    """Relative token-budget weights for `SessionStart` context injection."""

    rules_weight: float = DEFAULT_SESSION_START_RULES_WEIGHT
    handoff_weight: float = DEFAULT_SESSION_START_HANDOFF_WEIGHT
    state_weight: float = DEFAULT_SESSION_START_STATE_WEIGHT
    memory_weight: float = DEFAULT_SESSION_START_MEMORY_WEIGHT
    profile_weight: float = DEFAULT_SESSION_START_PROFILE_WEIGHT


@dataclass(frozen=True)
class CompactConfig:
    """Lossless compaction thresholds and archive destination settings."""

    state_max_entries: int = DEFAULT_STATE_MAX_ENTRIES
    handoff_max_entries: int = DEFAULT_HANDOFF_MAX_ENTRIES
    memory_max_entries: int = DEFAULT_MEMORY_MAX_ENTRIES
    decisions_max_entries: int = DEFAULT_DECISIONS_MAX_ENTRIES
    state_max_chars: int = DEFAULT_STATE_MAX_CHARS
    handoff_max_chars: int = DEFAULT_HANDOFF_MAX_CHARS
    memory_max_chars: int = DEFAULT_MEMORY_MAX_CHARS
    decisions_max_chars: int = DEFAULT_DECISIONS_MAX_CHARS
    stream_keep_days: int = DEFAULT_STREAM_KEEP_DAYS
    archive_dir: str = DEFAULT_COMPACT_ARCHIVE_DIR
    archive_subdir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "state_max_entries": self.state_max_entries,
            "handoff_max_entries": self.handoff_max_entries,
            "memory_max_entries": self.memory_max_entries,
            "decisions_max_entries": self.decisions_max_entries,
            "state_max_chars": self.state_max_chars,
            "handoff_max_chars": self.handoff_max_chars,
            "memory_max_chars": self.memory_max_chars,
            "decisions_max_chars": self.decisions_max_chars,
            "stream_keep_days": self.stream_keep_days,
            "archive_dir": self.archive_dir,
            "archive_subdir": self.archive_subdir,
        }


@dataclass(frozen=True)
class VerifyConfig:
    """Thresholds for read-only memory accuracy audit (`metis verify`)."""

    stale_days: int = DEFAULT_VERIFY_STALE_DAYS


@dataclass(frozen=True)
class HooksConfig:
    """Lifecycle hook policy configuration (`[hooks]`)."""

    stream_trace: bool = DEFAULT_STREAM_TRACE
    require_checkpoint_on_edit: bool = DEFAULT_REQUIRE_CHECKPOINT_ON_EDIT
    shard_stream_by_device: bool = DEFAULT_SHARD_STREAM_BY_DEVICE


_DEVICE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
# Device shard ledgers: `<stem>.<device_slug>.jsonl` (device slugs are `[a-z0-9_-]{1,32}`).
_STREAM_SHARD_DEVICE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


def get_device_slug() -> str:
    """Return a sanitized lowercase device identifier (`METIS_DEVICE_ID` or hostname)."""
    raw = os.environ.get(DEVICE_ID_ENV_VAR) or socket.gethostname() or "local"
    slug = _DEVICE_SLUG_RE.sub("-", raw.strip()).strip("-").lower()
    return slug[:32] or "local"


def _stream_ledger_files(base_file: Path) -> tuple[Path, ...]:
    """Return the existing base ledger plus every device shard (`<stem>.<device>.jsonl`).

    The base file always comes first; shards follow sorted by device name so merged
    reads are deterministic across platforms.
    """
    files: list[Path] = []
    if base_file.is_file():
        files.append(base_file)
    directory = base_file.parent
    if not directory.is_dir():
        return tuple(files)
    stem = base_file.stem
    suffix = base_file.suffix
    prefix = f"{stem}."
    shards: list[Path] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return tuple(files)
    for entry in entries:
        name = entry.name
        if not name.startswith(prefix) or not name.endswith(suffix):
            continue
        device = name[len(prefix) : len(name) - len(suffix)]
        if not _STREAM_SHARD_DEVICE_RE.match(device):
            continue
        if entry.is_file():
            shards.append(entry)
    shards.sort(key=lambda path: path.name)
    return (*files, *shards)


@dataclass(frozen=True)
class VaultConfig:
    """Resolved, validated configuration for a Metis vault."""

    vault_root: Path
    config_path: Path
    vault_name: str = DEFAULT_VAULT_NAME
    language: str = DEFAULT_LANGUAGE
    note_language: str = ""
    timezone: str = ""
    assistant_name: str = DEFAULT_ASSISTANT_NAME
    paths: VaultPaths = VaultPaths()
    mind_files: MindFiles = MindFiles()
    wiki_files: WikiFiles = WikiFiles()
    privacy: PrivacyConfig = PrivacyConfig()
    proposals: ProposalsConfig = ProposalsConfig()
    retrieval: RetrievalConfig = RetrievalConfig()
    session_start: SessionStartConfig = SessionStartConfig()
    compact: CompactConfig = CompactConfig()
    verify: VerifyConfig = VerifyConfig()
    hooks: HooksConfig = HooksConfig()

    @property
    def effective_note_language(self) -> str:
        """Primary language for vault note bodies (falls back to `language` when unset)."""
        return self.note_language.strip() or self.language

    def resolve_vault_path(self, relative_path: str) -> Path:
        """Resolve a vault-relative path and enforce it remains inside `vault_root`."""
        return _resolve_within_root(self.vault_root, relative_path, label="path")

    @property
    def mind_dir(self) -> Path:
        return self.resolve_vault_path(self.paths.mind)

    @property
    def stream_dir(self) -> Path:
        return self.resolve_vault_path(self.paths.stream)

    @property
    def wiki_dir(self) -> Path:
        return self.resolve_vault_path(self.paths.wiki)

    @property
    def tasks_dir(self) -> Path:
        return self.resolve_vault_path(self.paths.tasks)

    @property
    def inbox_dir(self) -> Path:
        return self.resolve_vault_path(self.paths.inbox)

    @property
    def projects_dir(self) -> Path:
        return self.resolve_vault_path(self.paths.projects)

    @property
    def areas_dir(self) -> Path:
        return self.resolve_vault_path(self.paths.areas)

    @property
    def archive_dir(self) -> Path:
        return self.resolve_vault_path(self.paths.archive)

    @property
    def compact_archive_dir(self) -> Path:
        """Resolved archive directory for lossless compaction outputs."""
        if self.compact.archive_dir:
            subdir = _validate_relative_subdir(
                self.compact.archive_dir,
                label="compact.archive_dir",
            )
            return _resolve_within_root(
                self.vault_root,
                subdir,
                label="compact.archive_dir",
            )
        if self.compact.archive_subdir:
            subdir = _validate_relative_subdir(
                self.compact.archive_subdir,
                label="compact.archive_subdir",
            )
            # Validate legacy `archive_subdir` resolves strictly inside `archive_dir` and `vault_root`.
            inside_archive = _resolve_within_root(
                self.archive_dir,
                subdir,
                label="compact.archive_subdir",
            )
            resolved = _resolve_within_root(
                self.vault_root,
                f"{self.paths.archive}/{subdir}",
                label="compact.archive_subdir",
            )
            if resolved != inside_archive:
                raise ConfigError(
                    "Configuration field 'compact.archive_subdir' must resolve inside 'paths.archive'."
                )
            return resolved

        inside_mind = _resolve_within_root(
            self.mind_dir,
            "archive",
            label="compact.archive_dir",
        )
        resolved = _resolve_within_root(
            self.vault_root,
            f"{self.paths.mind}/archive",
            label="compact.archive_dir",
        )
        if resolved != inside_mind:
            raise ConfigError(
                "Configuration field 'compact.archive_dir' must resolve inside 'paths.mind'."
            )
        return resolved

    @property
    def private_dir(self) -> Path:
        return self.resolve_vault_path(self.paths.private)

    @property
    def profile_file(self) -> Path:
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.mind}/{self.mind_files.profile}",
            label="mind_files.profile",
        )

    @property
    def memory_file(self) -> Path:
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.mind}/{self.mind_files.memory}",
            label="mind_files.memory",
        )

    @property
    def decisions_file(self) -> Path:
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.mind}/{self.mind_files.decisions}",
            label="mind_files.decisions",
        )

    @property
    def state_file(self) -> Path:
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.mind}/{self.mind_files.state}",
            label="mind_files.state",
        )

    @property
    def proposals_file(self) -> Path:
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.mind}/{self.mind_files.proposals}",
            label="mind_files.proposals",
        )

    @property
    def rules_file(self) -> Path:
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.mind}/{self.mind_files.rules}",
            label="mind_files.rules",
        )

    @property
    def handoff_file(self) -> Path:
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.mind}/{self.mind_files.handoff}",
            label="mind_files.handoff",
        )

    @property
    def checkpoints_file(self) -> Path:
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.stream}/{DEFAULT_CHECKPOINTS_FILENAME}",
            label="paths.stream",
        )

    @property
    def learnings_file(self) -> Path:
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.stream}/{DEFAULT_LEARNINGS_FILENAME}",
            label="paths.stream",
        )

    def stream_device_slug(self, device_slug: str | None = None) -> str:
        """Validated device slug used in sharded stream file names."""
        device = (device_slug or get_device_slug()).strip().lower()
        if not _STREAM_SHARD_DEVICE_RE.match(device):
            raise ConfigError(f"Invalid device slug for stream sharding: {device!r}")
        return device

    def _device_shard_file(self, base_filename: str, device_slug: str | None) -> Path:
        device = self.stream_device_slug(device_slug)
        stem, _, ext = base_filename.rpartition(".")
        return _resolve_within_root(
            self.vault_root,
            f"{self.paths.stream}/{stem}.{device}.{ext}",
            label="paths.stream",
        )

    def checkpoints_write_file(self, device_slug: str | None = None) -> Path:
        """Ledger that receives new checkpoints (device shard when `shard_stream_by_device`)."""
        if self.hooks.shard_stream_by_device:
            return self._device_shard_file(DEFAULT_CHECKPOINTS_FILENAME, device_slug)
        return self.checkpoints_file

    def learnings_write_file(self, device_slug: str | None = None) -> Path:
        """Ledger that receives new learnings/dismissals (device shard when sharding)."""
        if self.hooks.shard_stream_by_device:
            return self._device_shard_file(DEFAULT_LEARNINGS_FILENAME, device_slug)
        return self.learnings_file

    @property
    def checkpoint_ledger_files(self) -> tuple[Path, ...]:
        """Existing `checkpoints.jsonl` plus every `checkpoints.<device>.jsonl` shard."""
        return _stream_ledger_files(self.checkpoints_file)

    @property
    def learning_ledger_files(self) -> tuple[Path, ...]:
        """Existing `learnings.jsonl` plus every `learnings.<device>.jsonl` shard."""
        return _stream_ledger_files(self.learnings_file)

    @property
    def wiki_index_file(self) -> Path | None:
        if not self.wiki_files.index.strip():
            return None
        resolved = _resolve_within_root(
            self.vault_root,
            f"{self.paths.wiki}/{self.wiki_files.index}",
            label="wiki_files.index",
        )
        if resolved == self.wiki_dir:
            raise ConfigError(
                "Configuration field 'wiki_files.index' must name a file inside 'paths.wiki' or be empty to disable."
            )
        return resolved

    @property
    def private_paths(self) -> tuple[Path, ...]:
        """All configured private directories/files (always includes `paths.private`)."""
        paths: list[Path] = [self.private_dir]
        for extra in self.privacy.exclude_paths:
            resolved = self.resolve_vault_path(extra)
            if resolved not in paths:
                paths.append(resolved)
        return tuple(paths)

    @property
    def protected_file_paths(self) -> tuple[Path, ...]:
        """Resolved paths gated behind `mind/proposals.md` approval."""
        if self.proposals.protected_files is None:
            raw_items = (self.profile_file, self.decisions_file)
            deduped: list[Path] = []
            for path in raw_items:
                if path not in deduped:
                    deduped.append(path)
            return tuple(deduped)

        root = self.vault_root.resolve()
        proposals_rel_lower = self.proposals_file.relative_to(root).as_posix().lower()
        private_prefixes = tuple(
            p.relative_to(root).as_posix().lower() for p in self.private_paths
        )

        deduped = []
        seen_lower: set[str] = set()
        for rel in self.proposals.protected_files:
            if any(ch in rel for ch in ("\x00", "\r", "\n", ":")):
                raise ConfigError(
                    f"Configuration field 'proposals.protected_files' contains invalid characters: {rel!r}"
                )
            cleaned = rel.strip().replace("\\", "/")
            parts = [part for part in cleaned.split("/") if part and part != "."]
            if not parts:
                raise ConfigError(
                    f"Configuration field 'proposals.protected_files' must name a '.md' file: {rel!r}"
                )
            for part in parts:
                if part.startswith("."):
                    raise ConfigError(
                        f"Configuration field 'proposals.protected_files' cannot target hidden paths: {rel!r}"
                    )
                if part.endswith((".", " ")):
                    raise ConfigError(
                        f"Configuration field 'proposals.protected_files' contains invalid trailing dot/space: {rel!r}"
                    )
            if not parts[-1].lower().endswith(".md"):
                raise ConfigError(
                    f"Configuration field 'proposals.protected_files' must target a '.md' file: {rel!r}"
                )

            resolved = _resolve_within_root(
                self.vault_root,
                rel,
                label="proposals.protected_files",
            )
            rel_posix_lower = resolved.relative_to(root).as_posix().lower()
            if rel_posix_lower == proposals_rel_lower:
                raise ConfigError(
                    "Configuration field 'proposals.protected_files' cannot include the proposals file itself."
                )
            if any(
                rel_posix_lower == prefix or rel_posix_lower.startswith(f"{prefix}/")
                for prefix in private_prefixes
            ):
                raise ConfigError(
                    f"Configuration field 'proposals.protected_files' cannot target a private path: {rel!r}"
                )
            if resolved.is_dir():
                raise ConfigError(
                    f"Configuration field 'proposals.protected_files' points to a directory, expected '.md' file: {rel!r}"
                )
            if rel_posix_lower not in seen_lower:
                seen_lower.add(rel_posix_lower)
                deduped.append(resolved)
        return tuple(deduped)

    @property
    def protected_files(self) -> tuple[str, ...]:
        """Normalized vault-relative POSIX paths for all configured protected files."""
        root = self.vault_root.resolve()
        return tuple(p.relative_to(root).as_posix() for p in self.protected_file_paths)

    @property
    def runtime_state_dir(self) -> Path:
        """Deterministic runtime state directory stored strictly outside the vault."""
        return get_runtime_state_dir(self.vault_root)

    @property
    def search_db_path(self) -> Path:
        """Path to the local SQLite FTS5 index database outside the vault."""
        return self.runtime_state_dir / "search.sqlite3"

    def to_dict(self) -> dict[str, Any]:
        """Serialize resolved vault configuration into a JSON-compatible dictionary."""
        return {
            "vault_root": str(self.vault_root),
            "config_path": str(self.config_path),
            "config_exists": self.config_path.is_file(),
            "vault_name": self.vault_name,
            "language": self.language,
            "note_language": self.effective_note_language,
            "timezone": self.timezone,
            "assistant_name": self.assistant_name,
            "paths": {
                "mind": str(self.mind_dir),
                "stream": str(self.stream_dir),
                "wiki": str(self.wiki_dir),
                "tasks": str(self.tasks_dir),
                "inbox": str(self.inbox_dir),
                "projects": str(self.projects_dir),
                "areas": str(self.areas_dir),
                "archive": str(self.archive_dir),
                "private": str(self.private_dir),
            },
            "mind_files": {
                "profile": self.mind_files.profile,
                "memory": self.mind_files.memory,
                "decisions": self.mind_files.decisions,
                "state": self.mind_files.state,
                "proposals": self.mind_files.proposals,
                "rules": self.mind_files.rules,
                "handoff": self.mind_files.handoff,
            },
            "wiki_files": {
                "index": self.wiki_files.index,
            },
            "privacy": {
                "exclude_paths": list(self.privacy.exclude_paths),
                "private_visibility_values": list(self.privacy.private_visibility_values),
            },
            "protected_files": list(self.protected_files),
            "retrieval": {
                "max_tokens": self.retrieval.max_tokens,
                "pre_invocation_max_tokens": self.retrieval.pre_invocation_max_tokens,
            },
            "session_start": {
                "rules_weight": self.session_start.rules_weight,
                "handoff_weight": self.session_start.handoff_weight,
                "state_weight": self.session_start.state_weight,
                "memory_weight": self.session_start.memory_weight,
                "profile_weight": self.session_start.profile_weight,
            },
            "compact": self.compact.to_dict(),
            "compact_archive_dir": str(self.compact_archive_dir),
            "verify": {"stale_days": self.verify.stale_days},
            "hooks": {
                "stream_trace": self.hooks.stream_trace,
                "require_checkpoint_on_edit": self.hooks.require_checkpoint_on_edit,
                "shard_stream_by_device": self.hooks.shard_stream_by_device,
            },
            "runtime_state_dir": str(self.runtime_state_dir),
            "search_db_path": str(self.search_db_path),
        }


def _validate_relative_subdir(rel_path: str, *, label: str) -> str:
    """Validate that `rel_path` is a clean relative subdirectory without traversal."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ConfigError(f"Configuration field '{label}' must be a non-empty string.")
    if any(ord(ch) < 32 or ch == ":" for ch in rel_path):
        raise ConfigError(
            f"Configuration field '{label}' contains invalid path characters: {rel_path!r}"
        )
    if rel_path != rel_path.rstrip(" \t"):
        raise ConfigError(
            f"Configuration field '{label}' must not have trailing whitespace: {rel_path!r}"
        )

    cleaned = rel_path.strip().replace("\\", "/")
    candidate_rel = Path(cleaned)
    if candidate_rel.is_absolute() or cleaned.startswith("/") or bool(candidate_rel.anchor):
        raise ConfigError(
            f"Configuration field '{label}' must be relative, got: {rel_path!r}"
        )
    if ".." in candidate_rel.parts:
        raise ConfigError(
            f"Configuration field '{label}' must not contain '..': {rel_path!r}"
        )
    stripped = cleaned.strip("/")
    if not stripped or stripped == ".":
        raise ConfigError(
            f"Configuration field '{label}' must name a subdirectory, got: {rel_path!r}"
        )
    for seg in stripped.split("/"):
        if not seg:
            continue
        if seg in (".", "..") or seg.endswith(".") or seg != seg.rstrip(" \t"):
            raise ConfigError(
                f"Configuration field '{label}' contains an invalid path segment {seg!r}: {rel_path!r}"
            )
    return stripped


def _resolve_within_root(vault_root: Path, rel_path: str, *, label: str) -> Path:
    """Validate that `rel_path` is relative and resolves inside `vault_root`."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ConfigError(f"Configuration field '{label}' must be a non-empty string.")

    cleaned = rel_path.strip().replace("\\", "/")
    candidate_rel = Path(cleaned)
    if candidate_rel.is_absolute() or cleaned.startswith("/") or bool(candidate_rel.anchor):
        raise ConfigError(
            f"Configuration field '{label}' must be relative to the vault root, got: {rel_path!r}"
        )

    root_resolved = vault_root.resolve()
    resolved = (root_resolved / candidate_rel).resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ConfigError(
            f"Configuration field '{label}' escapes the vault root: {rel_path!r}"
        ) from exc

    if resolved == root_resolved:
        raise ConfigError(
            f"Configuration field '{label}' cannot point to the vault root itself: {rel_path!r}"
        )
    return resolved


def _get_table(raw: dict[str, Any], section: str) -> dict[str, Any]:
    val = raw.get(section)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ConfigError(f"Section '[{section}]' must be a TOML table.")
    return val


def _get_str(table: dict[str, Any], key: str, default: str, *, section: str) -> str:
    val = table.get(key, default)
    if not isinstance(val, str) or not val.strip():
        raise ConfigError(f"'{section}.{key}' must be a non-empty string.")
    return val.strip()


def _get_optional_str(table: dict[str, Any], key: str, default: str, *, section: str) -> str:
    val = table.get(key, default)
    if not isinstance(val, str):
        raise ConfigError(f"'{section}.{key}' must be a string.")
    return val.strip()


def _get_str_list(table: dict[str, Any], key: str, default: tuple[str, ...], *, section: str) -> tuple[str, ...]:
    if key not in table:
        return default
    val = table[key]
    if not isinstance(val, list) or not all(isinstance(item, str) and item.strip() for item in val):
        raise ConfigError(f"'{section}.{key}' must be a list of non-empty strings.")
    return tuple(item.strip() for item in val)


def _get_positive_int(table: dict[str, Any], key: str, default: int, *, section: str) -> int:
    val = table.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ConfigError(f"'{section}.{key}' must be a positive integer.")
    return val


def _get_non_negative_int(table: dict[str, Any], key: str, default: int, *, section: str) -> int:
    val = table.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ConfigError(f"'{section}.{key}' must be a non-negative integer.")
    return val


def _get_bool(table: dict[str, Any], key: str, default: bool, *, section: str) -> bool:
    val = table.get(key, default)
    if not isinstance(val, bool):
        raise ConfigError(f"'{section}.{key}' must be a boolean (true or false).")
    return val


def _get_non_negative_float(
    table: dict[str, Any], key: str, default: float, *, section: str
) -> float:
    val = table.get(key, default)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"'{section}.{key}' must be a non-negative number.")
    fval = float(val)
    if not math.isfinite(fval) or fval < 0.0:
        raise ConfigError(f"'{section}.{key}' must be a finite non-negative number.")
    return fval


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip("-").lower()
    return slug or "vault"


def get_base_state_dir() -> Path:
    """Return the cross-platform base directory for Metis runtime state."""
    override = os.environ.get(STATE_DIR_ENV_VAR)
    if override and override.strip():
        return Path(override.strip()).expanduser().resolve()

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data).resolve() / "metis"
        return (Path.home() / "AppData" / "Local" / "metis").resolve()

    if sys.platform == "darwin":
        return (Path.home() / "Library" / "Application Support" / "metis").resolve()

    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state).expanduser().resolve() / "metis"
    return (Path.home() / ".local" / "state" / "metis").resolve()


def get_runtime_state_dir(vault_root: Path) -> Path:
    """Return a unique runtime state directory outside `vault_root`."""
    resolved_vault = vault_root.resolve()
    digest = hashlib.sha256(str(resolved_vault).encode("utf-8")).hexdigest()[:12]
    vault_id = f"{_slugify(resolved_vault.name)}-{digest}"
    state_dir = (get_base_state_dir() / "vaults" / vault_id).resolve()

    try:
        state_dir.relative_to(resolved_vault)
    except ValueError:
        return state_dir

    raise ConfigError(
        f"Runtime state directory ({state_dir}) must not be inside the vault ({resolved_vault})."
    )


def find_vault_root(start_path: str | Path | None = None) -> Path | None:
    """Walk upward from `start_path` (default: cwd) to locate a vault containing `config.toml`."""
    current = Path(start_path).resolve() if start_path is not None else Path.cwd().resolve()
    if current.is_file():
        current = current.parent

    for directory in (current, *current.parents):
        if (directory / CONFIG_FILENAME).is_file():
            return directory
    return None


def load_config(
    vault_root: str | Path,
    *,
    require_file: bool = False,
) -> VaultConfig:
    """Load and validate `config.toml` for `vault_root`.

    When `require_file=False` (default) and `config.toml` does not exist yet,
    the default schema is returned. Any path overrides are validated to ensure
    they stay strictly within `vault_root`.
    """
    root = Path(vault_root).expanduser().resolve()
    config_path = root / CONFIG_FILENAME

    raw: dict[str, Any] = {}
    if config_path.is_file():
        try:
            with config_path.open("rb") as fh:
                parsed = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Invalid TOML in {config_path}: {exc}") from exc
        except OSError as exc:
            raise ConfigError(f"Could not read {config_path}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ConfigError(f"Root of {config_path} must be a TOML table.")
        raw = parsed
    elif require_file:
        raise ConfigError(f"Vault configuration file not found: {config_path}")

    return build_config_from_raw(root, raw)


def build_config_from_raw(vault_root: str | Path, raw: dict[str, Any]) -> VaultConfig:
    """Validate an already-parsed `config.toml` table for `vault_root` (no file I/O)."""
    root = Path(vault_root).expanduser().resolve()
    config_path = root / CONFIG_FILENAME
    vault_tbl = _get_table(raw, "vault")
    assistant_tbl = _get_table(raw, "assistant")
    paths_tbl = _get_table(raw, "paths")
    mind_tbl = _get_table(raw, "mind_files")
    wiki_tbl = _get_table(raw, "wiki_files")
    privacy_tbl = _get_table(raw, "privacy")
    proposals_tbl = _get_table(raw, "proposals")
    retrieval_tbl = _get_table(raw, "retrieval")
    session_start_tbl = _get_table(raw, "session_start")
    compact_tbl = _get_table(raw, "compact")
    verify_tbl = _get_table(raw, "verify")
    hooks_tbl = _get_table(raw, "hooks")

    vault_name = _get_str(vault_tbl, "name", DEFAULT_VAULT_NAME, section="vault")
    language = _get_str(vault_tbl, "language", DEFAULT_LANGUAGE, section="vault")
    note_language = _get_optional_str(vault_tbl, "note_language", "", section="vault")
    if not note_language and "note_language" in retrieval_tbl:
        note_language = _get_optional_str(retrieval_tbl, "note_language", "", section="retrieval")
    timezone = _get_optional_str(vault_tbl, "timezone", "", section="vault")
    assistant_name = _get_optional_str(
        assistant_tbl, "name", DEFAULT_ASSISTANT_NAME, section="assistant"
    )

    defaults_paths = VaultPaths()
    paths = VaultPaths(
        mind=_get_str(paths_tbl, "mind", defaults_paths.mind, section="paths"),
        stream=_get_str(paths_tbl, "stream", defaults_paths.stream, section="paths"),
        wiki=_get_str(paths_tbl, "wiki", defaults_paths.wiki, section="paths"),
        tasks=_get_str(paths_tbl, "tasks", defaults_paths.tasks, section="paths"),
        inbox=_get_str(paths_tbl, "inbox", defaults_paths.inbox, section="paths"),
        projects=_get_str(paths_tbl, "projects", defaults_paths.projects, section="paths"),
        areas=_get_str(paths_tbl, "areas", defaults_paths.areas, section="paths"),
        archive=_get_str(paths_tbl, "archive", defaults_paths.archive, section="paths"),
        private=_get_str(paths_tbl, "private", defaults_paths.private, section="paths"),
    )

    defaults_mind = MindFiles()
    mind_files = MindFiles(
        profile=_get_str(mind_tbl, "profile", defaults_mind.profile, section="mind_files"),
        memory=_get_str(mind_tbl, "memory", defaults_mind.memory, section="mind_files"),
        decisions=_get_str(mind_tbl, "decisions", defaults_mind.decisions, section="mind_files"),
        state=_get_str(mind_tbl, "state", defaults_mind.state, section="mind_files"),
        proposals=_get_str(mind_tbl, "proposals", defaults_mind.proposals, section="mind_files"),
        rules=_get_str(mind_tbl, "rules", defaults_mind.rules, section="mind_files"),
        handoff=_get_str(mind_tbl, "handoff", defaults_mind.handoff, section="mind_files"),
    )

    defaults_wiki = WikiFiles()
    wiki_files = WikiFiles(
        index=_get_optional_str(wiki_tbl, "index", defaults_wiki.index, section="wiki_files"),
    )

    exclude_paths = _get_str_list(privacy_tbl, "exclude_paths", (), section="privacy")
    raw_vis_values = _get_str_list(
        privacy_tbl,
        "private_visibility_values",
        ("private",),
        section="privacy",
    )
    # Hard privacy floor: "private" can never be disabled via config.
    vis_normalized = tuple(
        dict.fromkeys(["private", *(v.lower() for v in raw_vis_values)])
    )
    privacy = PrivacyConfig(
        exclude_paths=exclude_paths,
        private_visibility_values=vis_normalized,
    )

    if "protected_files" in proposals_tbl:
        raw_protected: tuple[str, ...] | None = _get_str_list(
            proposals_tbl,
            "protected_files",
            (),
            section="proposals",
        )
    else:
        raw_protected = None
    proposals = ProposalsConfig(protected_files=raw_protected)

    retrieval = RetrievalConfig(
        max_tokens=_get_positive_int(
            retrieval_tbl, "max_tokens", DEFAULT_MAX_TOKENS, section="retrieval"
        ),
        pre_invocation_max_tokens=_get_positive_int(
            retrieval_tbl,
            "pre_invocation_max_tokens",
            DEFAULT_PRE_INVOCATION_MAX_TOKENS,
            section="retrieval",
        ),
    )

    session_start = SessionStartConfig(
        rules_weight=_get_non_negative_float(
            session_start_tbl,
            "rules_weight",
            DEFAULT_SESSION_START_RULES_WEIGHT,
            section="session_start",
        ),
        handoff_weight=_get_non_negative_float(
            session_start_tbl,
            "handoff_weight",
            DEFAULT_SESSION_START_HANDOFF_WEIGHT,
            section="session_start",
        ),
        state_weight=_get_non_negative_float(
            session_start_tbl,
            "state_weight",
            DEFAULT_SESSION_START_STATE_WEIGHT,
            section="session_start",
        ),
        memory_weight=_get_non_negative_float(
            session_start_tbl,
            "memory_weight",
            DEFAULT_SESSION_START_MEMORY_WEIGHT,
            section="session_start",
        ),
        profile_weight=_get_non_negative_float(
            session_start_tbl,
            "profile_weight",
            DEFAULT_SESSION_START_PROFILE_WEIGHT,
            section="session_start",
        ),
    )

    compact = CompactConfig(
        state_max_entries=_get_positive_int(
            compact_tbl, "state_max_entries", DEFAULT_STATE_MAX_ENTRIES, section="compact"
        ),
        handoff_max_entries=_get_positive_int(
            compact_tbl, "handoff_max_entries", DEFAULT_HANDOFF_MAX_ENTRIES, section="compact"
        ),
        memory_max_entries=_get_positive_int(
            compact_tbl, "memory_max_entries", DEFAULT_MEMORY_MAX_ENTRIES, section="compact"
        ),
        decisions_max_entries=_get_positive_int(
            compact_tbl,
            "decisions_max_entries",
            DEFAULT_DECISIONS_MAX_ENTRIES,
            section="compact",
        ),
        state_max_chars=_get_non_negative_int(
            compact_tbl, "state_max_chars", DEFAULT_STATE_MAX_CHARS, section="compact"
        ),
        handoff_max_chars=_get_non_negative_int(
            compact_tbl, "handoff_max_chars", DEFAULT_HANDOFF_MAX_CHARS, section="compact"
        ),
        memory_max_chars=_get_non_negative_int(
            compact_tbl, "memory_max_chars", DEFAULT_MEMORY_MAX_CHARS, section="compact"
        ),
        decisions_max_chars=_get_non_negative_int(
            compact_tbl,
            "decisions_max_chars",
            DEFAULT_DECISIONS_MAX_CHARS,
            section="compact",
        ),
        stream_keep_days=_get_positive_int(
            compact_tbl, "stream_keep_days", DEFAULT_STREAM_KEEP_DAYS, section="compact"
        ),
        archive_dir=(
            _validate_relative_subdir(
                compact_tbl["archive_dir"],
                label="compact.archive_dir",
            )
            if "archive_dir" in compact_tbl
            else DEFAULT_COMPACT_ARCHIVE_DIR
        ),
        archive_subdir=(
            _validate_relative_subdir(
                compact_tbl["archive_subdir"],
                label="compact.archive_subdir",
            )
            if "archive_subdir" in compact_tbl
            else ""
        ),
    )

    verify = VerifyConfig(
        stale_days=_get_positive_int(
            verify_tbl, "stale_days", DEFAULT_VERIFY_STALE_DAYS, section="verify"
        ),
    )

    hooks = HooksConfig(
        stream_trace=_get_bool(
            hooks_tbl,
            "stream_trace",
            DEFAULT_STREAM_TRACE,
            section="hooks",
        ),
        require_checkpoint_on_edit=_get_bool(
            hooks_tbl,
            "require_checkpoint_on_edit",
            DEFAULT_REQUIRE_CHECKPOINT_ON_EDIT,
            section="hooks",
        ),
        shard_stream_by_device=_get_bool(
            hooks_tbl,
            "shard_stream_by_device",
            DEFAULT_SHARD_STREAM_BY_DEVICE,
            section="hooks",
        ),
    )

    config = VaultConfig(
        vault_root=root,
        config_path=config_path,
        vault_name=vault_name,
        language=language,
        note_language=note_language,
        timezone=timezone,
        assistant_name=assistant_name,
        paths=paths,
        mind_files=mind_files,
        wiki_files=wiki_files,
        privacy=privacy,
        proposals=proposals,
        retrieval=retrieval,
        session_start=session_start,
        compact=compact,
        verify=verify,
        hooks=hooks,
    )

    # Eagerly validate every configured path stays inside vault_root.
    _validate_all_paths(config)
    return config


def _validate_all_paths(config: VaultConfig) -> None:
    """Trigger resolution of every configured path to catch traversal early."""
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
        config.wiki_index_file,
        config.private_paths,
        config.protected_file_paths,
    )


def _toml_quote(value: str) -> str:
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def render_default_config_toml(
    *,
    vault_name: str = DEFAULT_VAULT_NAME,
    language: str = DEFAULT_LANGUAGE,
    assistant_name: str = DEFAULT_ASSISTANT_NAME,
    paths: VaultPaths | None = None,
) -> str:
    """Render a clean, commented `config.toml` for a new vault."""
    p = paths or VaultPaths()
    m = MindFiles()
    w = WikiFiles()
    mind_rel = p.mind.strip().replace("\\", "/")
    while mind_rel.startswith("./"):
        mind_rel = mind_rel[2:]
    mind_rel = mind_rel.strip("/") or "mind"
    protected_toml = ", ".join(
        _toml_quote(item)
        for item in (f"{mind_rel}/{m.profile}", f"{mind_rel}/{m.decisions}")
    )
    return "\n".join(
        [
            "# Metis Vault Configuration",
            "# All paths are relative to the vault root.",
            "",
            "[vault]",
            f"name = {_toml_quote(vault_name)}",
            f"language = {_toml_quote(language)}",
            f"# note_language = {_toml_quote(language)}  # optional: primary language of vault notes",
            '# timezone = "Europe/Istanbul"  # optional: IANA name for daily stream dates (default: system local)',
            "",
            "[assistant]",
            f"name = {_toml_quote(assistant_name)}",
            "",
            "[paths]",
            f"mind = {_toml_quote(p.mind)}",
            f"stream = {_toml_quote(p.stream)}",
            f"wiki = {_toml_quote(p.wiki)}",
            f"tasks = {_toml_quote(p.tasks)}",
            f"inbox = {_toml_quote(p.inbox)}",
            f"projects = {_toml_quote(p.projects)}",
            f"areas = {_toml_quote(p.areas)}",
            f"archive = {_toml_quote(p.archive)}",
            f"private = {_toml_quote(p.private)}",
            "",
            "[mind_files]",
            f"profile = {_toml_quote(m.profile)}",
            f"memory = {_toml_quote(m.memory)}",
            f"decisions = {_toml_quote(m.decisions)}",
            f"state = {_toml_quote(m.state)}",
            f"proposals = {_toml_quote(m.proposals)}",
            f"rules = {_toml_quote(m.rules)}",
            f"handoff = {_toml_quote(m.handoff)}",
            "",
            "[wiki_files]",
            '# Set index = "" to disable wiki index catalog checks.',
            f"index = {_toml_quote(w.index)}",
            "",
            "[privacy]",
            "# Extra vault-relative paths excluded from hooks, search, lint, and distillation.",
            "exclude_paths = []",
            'private_visibility_values = ["private"]',
            "",
            "[proposals]",
            "# Vault-relative files gated behind mind/proposals.md approval (blocked from direct writes).",
            f"protected_files = [{protected_toml}]",
            "",
            "[retrieval]",
            f"max_tokens = {DEFAULT_MAX_TOKENS}",
            f"pre_invocation_max_tokens = {DEFAULT_PRE_INVOCATION_MAX_TOKENS}",
            "",
            "[session_start]",
            "# Relative token-budget weights for SessionStart mind injection (redistributed when a file is empty/missing).",
            f"rules_weight = {DEFAULT_SESSION_START_RULES_WEIGHT:.2f}",
            f"handoff_weight = {DEFAULT_SESSION_START_HANDOFF_WEIGHT:.2f}",
            f"state_weight = {DEFAULT_SESSION_START_STATE_WEIGHT:.2f}",
            f"memory_weight = {DEFAULT_SESSION_START_MEMORY_WEIGHT:.2f}",
            f"profile_weight = {DEFAULT_SESSION_START_PROFILE_WEIGHT:.2f}",
            "",
            "[compact]",
            f"state_max_entries = {DEFAULT_STATE_MAX_ENTRIES}",
            f"handoff_max_entries = {DEFAULT_HANDOFF_MAX_ENTRIES}",
            f"memory_max_entries = {DEFAULT_MEMORY_MAX_ENTRIES}",
            f"decisions_max_entries = {DEFAULT_DECISIONS_MAX_ENTRIES}",
            "# Per-file character caps (0 = disabled).",
            f"state_max_chars = {DEFAULT_STATE_MAX_CHARS}",
            f"handoff_max_chars = {DEFAULT_HANDOFF_MAX_CHARS}",
            f"memory_max_chars = {DEFAULT_MEMORY_MAX_CHARS}",
            f"decisions_max_chars = {DEFAULT_DECISIONS_MAX_CHARS}",
            f"stream_keep_days = {DEFAULT_STREAM_KEEP_DAYS}",
            "# Agent compaction archive directory (keeps manual user archives in paths.archive separate).",
            f"archive_dir = {_toml_quote(f'{mind_rel}/archive')}",
            "",
            "[verify]",
            f"stale_days = {DEFAULT_VERIFY_STALE_DAYS}",
            "",
            "[hooks]",
            "stream_trace = false",
            "require_checkpoint_on_edit = true",
            "# Multi-device sync: write checkpoints/learnings to stream/<ledger>.<device>.jsonl",
            "# (device = METIS_DEVICE_ID or hostname) so Git-synced devices never conflict.",
            "shard_stream_by_device = false",
            "",
        ]
    )
