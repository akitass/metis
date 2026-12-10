"""Guided vault onboarding, existing-vault adoption, and non-destructive bootstrap (`metis init`).

Creates `config.toml`, resolves all directories strictly from config, writes
minimal starter files for `mind/` (plus optional folders and `wiki/index.md`
when `--scaffold` is requested), and vault-level `AGENTS.md` / `CLAUDE.md`
(loaded from `metis/templates/vault_agents.md`),
supports zero-destructive adoption of existing Obsidian vaults (`--adopt`) with
idempotent marked-block integration (`<!-- metis:start --> ... <!-- metis:end -->`),
supports zero-write `--dry-run` previews, optionally installs harness adapters,
and keeps Git strictly optional for non-technical users.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
from typing import Any

from metis._io import atomic_write_text, fence_line_mask
from metis.adapters import INSTALLABLE_ADAPTERS
from metis.adapters.hermes import HERMES_HOOK_NAME, HERMES_SKILL_NAME
from metis.config import (
    CONFIG_FILENAME,
    DEFAULT_ASSISTANT_NAME,
    DEFAULT_LANGUAGE,
    VaultConfig,
    VaultPaths,
    load_config,
    render_default_config_toml,
)
from metis.hooks import install_hooks
from metis.search import index_vault

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
VAULT_AGENTS_TEMPLATE_PATH = TEMPLATE_DIR / "vault_agents.md"
VAULT_CLAUDE_TEMPLATE_PATH = TEMPLATE_DIR / "vault_claude.md"

METIS_BLOCK_START = "<!-- metis:start -->"
METIS_BLOCK_END = "<!-- metis:end -->"

_PREFIX_NUM_RE = re.compile(r"^\d+[\s._-]+")
_NORMALIZE_SEP_RE = re.compile(r"[\s_]+")

# Ordered with `private` first so sensitive folders are always claimed before generic slots.
_ADOPT_SLOT_ORDER: tuple[str, ...] = (
    "private",
    "inbox",
    "wiki",
    "tasks",
    "projects",
    "areas",
    "archive",
    "stream",
    "mind",
)

_ADOPT_ALIASES: dict[str, tuple[str, ...]] = {
    "private": ("private", "personal", "secret", "secrets", "confidential", "diary", "vault-private"),
    "inbox": ("inbox", "triage", "capture", "clippings", "clipper", "unsorted"),
    "wiki": ("wiki", "kb", "knowledge", "knowledge-base", "notes", "permanent", "reference", "references", "evergreen", "zettelkasten", "slipbox", "atlas"),
    "tasks": ("tasks", "task", "todos", "todo", "actions"),
    "projects": ("projects", "project", "work"),
    "areas": ("areas", "area", "spaces", "topics"),
    "archive": ("archive", "archives", "archived", "old"),
    "stream": ("stream", "daily", "daily-notes", "dailies", "journal", "journals", "logs", "log", "timeline"),
    "mind": ("mind", "memory", "brain", "meta"),
}


@dataclass(frozen=True)
class AdoptionDiscovery:
    """Read-only discovery summary for an existing Obsidian/Markdown vault."""

    vault_root: str
    has_obsidian: bool
    has_config: bool
    existing_dirs: tuple[str, ...]
    suggested_paths: VaultPaths
    discovered_mappings: dict[str, str]
    unmapped_dirs: tuple[str, ...]
    existing_markdown_files: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "vault_root": self.vault_root,
            "has_obsidian": self.has_obsidian,
            "has_config": self.has_config,
            "existing_dirs": list(self.existing_dirs),
            "suggested_paths": {
                "mind": self.suggested_paths.mind,
                "stream": self.suggested_paths.stream,
                "wiki": self.suggested_paths.wiki,
                "tasks": self.suggested_paths.tasks,
                "inbox": self.suggested_paths.inbox,
                "projects": self.suggested_paths.projects,
                "areas": self.suggested_paths.areas,
                "archive": self.suggested_paths.archive,
                "private": self.suggested_paths.private,
            },
            "discovered_mappings": dict(self.discovered_mappings),
            "unmapped_dirs": list(self.unmapped_dirs),
            "existing_markdown_files": self.existing_markdown_files,
        }


@dataclass(frozen=True)
class OnboardingAnswers:
    """User choices collected during onboarding (interactive or CLI flags)."""

    vault_name: str
    assistant_name: str = DEFAULT_ASSISTANT_NAME
    language: str = DEFAULT_LANGUAGE
    user_name: str = ""
    focus_areas: tuple[str, ...] = ()
    communication_style: str = ""
    adapters: tuple[str, ...] = ("antigravity",)
    init_git: bool = False
    paths: VaultPaths | None = None
    python_cmd: str | None = None
    adopt: bool = False
    scaffold: bool = False


@dataclass(frozen=True)
class InitResult:
    """Structured summary of vault initialization or adoption (live or dry-run)."""

    vault_root: str
    config_path: str
    created_dirs: tuple[str, ...] = ()
    created_files: tuple[str, ...] = ()
    updated_files: tuple[str, ...] = ()
    skipped_files: tuple[str, ...] = ()
    installed_hooks: tuple[str, ...] = ()
    git_initialized: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)
    dry_run: bool = False
    adopt: bool = False
    scaffold: bool = False
    discovered_paths: dict[str, str] = field(default_factory=dict)
    has_obsidian: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "vault_root": self.vault_root,
            "config_path": self.config_path,
            "dry_run": self.dry_run,
            "adopt": self.adopt,
            "scaffold": self.scaffold,
            "has_obsidian": self.has_obsidian,
            "discovered_paths": dict(self.discovered_paths),
            "created_dirs": list(self.created_dirs),
            "created_files": list(self.created_files),
            "updated_files": list(self.updated_files),
            "skipped_files": list(self.skipped_files),
            "installed_hooks": list(self.installed_hooks),
            "git_initialized": self.git_initialized,
            "warnings": list(self.warnings),
        }
        return payload


def _normalize_dir_token(name: str) -> str:
    stripped = _PREFIX_NUM_RE.sub("", name.strip())
    normalized = _NORMALIZE_SEP_RE.sub("-", stripped.lower()).strip("-")
    return normalized


def _is_link_or_junction(path: Path) -> bool:
    is_junc = getattr(path, "is_junction", None)
    return path.is_symlink() or (callable(is_junc) and bool(is_junc()))


def discover_vault_layout(vault_root: str | Path) -> AdoptionDiscovery:
    """Inspect an existing vault directory read-only and suggest `VaultPaths` mappings.

    Never reads or modifies hidden dot-directories (`.obsidian/`, `.git/`, etc.)
    or symlinks/junctions escaping the vault.
    """
    root = Path(vault_root).expanduser().resolve()
    has_obsidian = (root / ".obsidian").is_dir() if root.is_dir() else False
    has_config = (root / CONFIG_FILENAME).is_file() if root.is_dir() else False

    top_dirs: list[str] = []
    if root.is_dir():
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith("."):
                continue
            if _is_link_or_junction(entry):
                try:
                    entry.resolve().relative_to(root)
                except (OSError, ValueError):
                    continue
            if entry.is_dir():
                top_dirs.append(entry.name)

    defaults = VaultPaths()
    default_map = {
        "mind": defaults.mind,
        "stream": defaults.stream,
        "wiki": defaults.wiki,
        "tasks": defaults.tasks,
        "inbox": defaults.inbox,
        "projects": defaults.projects,
        "areas": defaults.areas,
        "archive": defaults.archive,
        "private": defaults.private,
    }

    claimed_lower: set[str] = set()
    discovered: dict[str, str] = {}

    # Pass 1: exact canonical or normalized slot-name matches (e.g. `00-Inbox`, `Wiki`, `Private`).
    for slot in _ADOPT_SLOT_ORDER:
        aliases = _ADOPT_ALIASES[slot]
        best: str | None = None
        # Priority A: exact default name (case-insensitive)
        for d in top_dirs:
            if d.lower() in claimed_lower:
                continue
            if d.lower() == default_map[slot].lower():
                best = d
                break
        # Priority B: normalized token matches primary slot name (e.g. `00-Inbox` -> `inbox`)
        if best is None:
            for d in top_dirs:
                if d.lower() in claimed_lower:
                    continue
                if _normalize_dir_token(d) == slot:
                    best = d
                    break
        # Priority C: normalized token matches a known alias in priority order
        if best is None:
            for alias in aliases:
                for d in top_dirs:
                    if d.lower() in claimed_lower:
                        continue
                    if _normalize_dir_token(d) == alias:
                        best = d
                        break
                if best is not None:
                    break

        if best is not None:
            discovered[slot] = best
            claimed_lower.add(best.lower())

    final_map: dict[str, str] = {}
    for slot in ("mind", "stream", "wiki", "tasks", "inbox", "projects", "areas", "archive", "private"):
        if slot in discovered:
            final_map[slot] = discovered[slot]
        else:
            candidate = default_map[slot]
            # Avoid silently colliding case-insensitively with an existing claimed dir on Windows.
            if candidate.lower() in claimed_lower:
                candidate = f"metis-{slot}"
            final_map[slot] = candidate
            claimed_lower.add(candidate.lower())

    suggested = VaultPaths(**final_map)
    unmapped = tuple(d for d in top_dirs if d not in discovered.values())

    # Count non-hidden, non-private Markdown notes via os.walk (pruning hidden/private/links in-place).
    md_count = 0
    if root.is_dir():
        private_name_lower = suggested.private.lower()
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            current = Path(dirpath)
            is_top = current == root
            kept_dirs: list[str] = []
            for dname in dirnames:
                if dname.startswith("."):
                    continue
                if is_top and dname.lower() == private_name_lower:
                    continue
                sub = current / dname
                if _is_link_or_junction(sub):
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in filenames:
                if fname.startswith(".") or not fname.lower().endswith(".md"):
                    continue
                fpath = current / fname
                if _is_link_or_junction(fpath):
                    continue
                if fpath.is_file():
                    md_count += 1

    return AdoptionDiscovery(
        vault_root=str(root),
        has_obsidian=has_obsidian,
        has_config=has_config,
        existing_dirs=tuple(top_dirs),
        suggested_paths=suggested,
        discovered_mappings=discovered,
        unmapped_dirs=unmapped,
        existing_markdown_files=md_count,
    )


def _html_comment_mask_excluding_metis_markers(lines: list[str]) -> list[bool]:
    """Mark lines inside non-Metis HTML comments so stray fences inside comments don't fool scanning."""
    masked = [False] * len(lines)
    in_comment = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not in_comment and stripped in (METIS_BLOCK_START, METIS_BLOCK_END):
            continue
        if not in_comment:
            start_pos = line.find("<!--")
            if start_pos != -1:
                end_pos = line.find("-->", start_pos + 4)
                if end_pos == -1:
                    masked[idx] = True
                    in_comment = True
        else:
            masked[idx] = True
            if "-->" in line:
                in_comment = False
    return masked


def merge_marked_metis_block(
    existing_text: str,
    metis_content: str,
    *,
    filename: str = "AGENTS.md",
) -> tuple[str, str]:
    """Idempotently integrate `metis_content` inside `<!-- metis:start --> ... <!-- metis:end -->`.

    Preserves all existing user content outside the markers and ignores markers
    appearing inside Markdown fenced code blocks. Returns `(result_text, action)`
    where `action` is `'unchanged'`, `'updated'`, or `'appended'`.
    """
    newline = "\r\n" if "\r\n" in existing_text else "\n"
    clean = existing_text.lstrip("\ufeff")
    normalized = clean.replace("\r\n", "\n").replace("\r", "\n")

    block_body = metis_content.strip()
    marked_block = f"{METIS_BLOCK_START}\n{block_body}\n{METIS_BLOCK_END}"

    lines = normalized.split("\n")
    if normalized.endswith("\n"):
        lines = lines[:-1]
    comment_mask = _html_comment_mask_excluding_metis_markers(lines)
    sanitized_for_fence = ["" if comment_mask[i] else line for i, line in enumerate(lines)]
    in_fence = fence_line_mask(sanitized_for_fence)

    start_indices = [
        idx
        for idx, line in enumerate(lines)
        if not in_fence[idx] and not comment_mask[idx] and line.strip() == METIS_BLOCK_START
    ]
    end_indices = [
        idx
        for idx, line in enumerate(lines)
        if not in_fence[idx] and not comment_mask[idx] and line.strip() == METIS_BLOCK_END
    ]

    if len(start_indices) > 1 or len(end_indices) > 1:
        raise ValueError(
            f"Malformed Metis marker block in {filename}: found multiple start/end markers."
        )
    if bool(start_indices) != bool(end_indices):
        raise ValueError(
            f"Malformed Metis marker block in {filename}: unmatched {METIS_BLOCK_START}/{METIS_BLOCK_END} marker."
        )

    if start_indices and end_indices:
        s_idx, e_idx = start_indices[0], end_indices[0]
        if e_idx < s_idx:
            raise ValueError(
                f"Malformed Metis marker block in {filename}: {METIS_BLOCK_END} appears before {METIS_BLOCK_START}."
            )
        replacement_lines = marked_block.split("\n")
        new_lines = [*lines[:s_idx], *replacement_lines, *lines[e_idx + 1 :]]
        result_lf = "\n".join(new_lines) + "\n"
        result = result_lf.replace("\n", "\r\n") if newline == "\r\n" else result_lf
        if result == clean:
            return clean, "unchanged"
        return result, "updated"

    # Idempotency: if the existing file already matches the full Metis block verbatim (e.g.
    # created by an earlier `metis init` or `metis init --adopt`), do not duplicate it.
    if normalized.strip() == block_body:
        return clean, "unchanged"

    # Special idempotency check for CLAUDE.md already importing `@AGENTS.md`.
    if block_body == "@AGENTS.md" and any(
        not in_fence[idx] and not comment_mask[idx] and line.strip() == "@AGENTS.md"
        for idx, line in enumerate(lines)
    ):
        return clean, "unchanged"

    if not normalized.strip():
        result_lf = marked_block + "\n"
    else:
        base = normalized.rstrip("\n")
        result_lf = f"{base}\n\n{marked_block}\n"

    result = result_lf.replace("\n", "\r\n") if newline == "\r\n" else result_lf
    return result, "appended"


def _planned_hook_paths(root: Path, adapters: tuple[str, ...]) -> list[str]:
    """Compute vault-relative paths that `install_hooks` will create/update (read-only)."""
    planned: list[str] = []
    for adapter in dict.fromkeys(adapters):
        if adapter == "antigravity":
            planned.append(".agents/hooks.json")
        elif adapter == "claude":
            planned.append(".claude/settings.json")
        elif adapter == "codex":
            planned.extend([".codex/hooks.json", ".codex/config.toml"])
        elif adapter == "hermes":
            planned.extend(
                [
                    f".hermes/skills/{HERMES_SKILL_NAME}/SKILL.md",
                    f".hermes/hooks/{HERMES_HOOK_NAME}/HOOK.yaml",
                    f".hermes/hooks/{HERMES_HOOK_NAME}/handler.py",
                ]
            )
        else:
            raise ValueError(f"Unsupported hook adapter: {adapter!r}")
    return planned


def _norm_template_rel_path(raw: str) -> str:
    """Normalize a config relative path segment for clean Markdown template rendering."""
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def render_vault_agents_markdown(
    config: VaultConfig,
    *,
    template_path: Path | None = None,
) -> str:
    """Render the vault-level `AGENTS.md` / `CLAUDE.md` from the template file."""
    tpl_file = template_path or VAULT_AGENTS_TEMPLATE_PATH
    raw_template = tpl_file.read_text(encoding="utf-8")
    tpl = Template(raw_template)
    mind_dir = _norm_template_rel_path(config.paths.mind)
    stream_dir = _norm_template_rel_path(config.paths.stream)
    wiki_dir = _norm_template_rel_path(config.paths.wiki)
    tasks_dir = _norm_template_rel_path(config.paths.tasks)
    inbox_dir = _norm_template_rel_path(config.paths.inbox)
    projects_dir = _norm_template_rel_path(config.paths.projects)
    areas_dir = _norm_template_rel_path(config.paths.areas)
    archive_dir = _norm_template_rel_path(config.paths.archive)
    private_dir = _norm_template_rel_path(config.paths.private)
    index_name = _norm_template_rel_path(config.wiki_files.index)
    wiki_index_file = f"{wiki_dir}/{index_name}" if index_name else ""
    wiki_index_clause = f" and `{wiki_index_file}`" if index_name else ""
    return tpl.safe_substitute(
        vault_name=config.vault_name,
        assistant_name=config.assistant_name,
        language=config.language,
        mind_dir=mind_dir,
        stream_dir=stream_dir,
        wiki_dir=wiki_dir,
        tasks_dir=tasks_dir,
        inbox_dir=inbox_dir,
        projects_dir=projects_dir,
        areas_dir=areas_dir,
        archive_dir=archive_dir,
        private_dir=private_dir,
        profile_file=config.mind_files.profile,
        memory_file=config.mind_files.memory,
        decisions_file=config.mind_files.decisions,
        state_file=config.mind_files.state,
        proposals_file=config.mind_files.proposals,
        rules_file=config.mind_files.rules,
        handoff_file=config.mind_files.handoff,
        wiki_index_file=wiki_index_file,
        wiki_index_clause=wiki_index_clause,
    )


def render_vault_claude_markdown(
    *,
    template_path: Path | None = None,
) -> str:
    """Render the vault-level `CLAUDE.md` pointer from the template file."""
    tpl_file = template_path or VAULT_CLAUDE_TEMPLATE_PATH
    return tpl_file.read_text(encoding="utf-8")


def _render_profile_markdown(answers: OnboardingAnswers) -> str:
    has_personal_info = bool(
        answers.user_name.strip()
        or answers.focus_areas
        or answers.communication_style.strip()
    )
    if not has_personal_info:
        # Leave empty so the agent runs its brief first-run onboarding chat per AGENTS.md.
        return ""

    lines = ["# User Profile", ""]
    if answers.user_name.strip():
        lines.append(f"- Name: {answers.user_name.strip()}")
    if answers.assistant_name.strip():
        lines.append(f"- Assistant: {answers.assistant_name.strip()}")
    lines.append(f"- Preferred note language: {answers.language}")
    if answers.focus_areas:
        lines.append(f"- Focus areas: {', '.join(answers.focus_areas)}")
    if answers.communication_style.strip():
        lines.append(f"- Communication style: {answers.communication_style.strip()}")
    lines.append("")
    return "\n".join(lines)


def _render_starter_files(
    config: VaultConfig,
    answers: OnboardingAnswers,
    *,
    scaffold: bool = False,
    agents_template_path: Path | None = None,
) -> dict[Path, str]:
    agents_md = render_vault_agents_markdown(config, template_path=agents_template_path)
    claude_md = render_vault_claude_markdown()
    root = config.vault_root.resolve()
    starters: dict[Path, str] = {
        config.profile_file: _render_profile_markdown(answers),
        config.memory_file: "# Long-Term Memory\n\n<!-- Distilled, token-bounded facts live here. -->\n",
        config.decisions_file: "# Decisions\n\n<!-- Durable architectural, project, and personal decisions. -->\n",
        config.state_file: "# Active State\n\n<!-- Rolling cross-session handoff and current focus. -->\n",
        config.proposals_file: "# Pending Proposals\n\n<!-- Proposed updates to protected files awaiting user approval. -->\n",
        config.rules_file: "# User Rules\n\n<!-- Durable user rules and corrections. Optional inline scope: [scope: project-name] -->\n",
        config.handoff_file: "# Session Handoff\n\n<!-- One card per session: ## YYYY-MM-DD HH:MM · <label> · <session_id[:8]> -->\n",
        root / "AGENTS.md": agents_md,
        root / "CLAUDE.md": claude_md,
    }
    if scaffold and config.wiki_index_file is not None:
        starters[config.wiki_index_file] = "# Wiki Index\n\n<!-- Catalog of compiled wiki pages. -->\n"
    return starters


def _render_vault_gitignore() -> str:
    return "\n".join(
        [
            "# OS files",
            ".DS_Store",
            "Thumbs.db",
            "desktop.ini",
            "",
            "# Obsidian local UI state",
            ".obsidian/workspace.json",
            ".obsidian/workspace-mobile.json",
            ".trash/",
            "",
            "# Local databases / caches",
            "*.sqlite",
            "*.sqlite3",
            "*.db",
            "",
        ]
    )


def _safe_lexical_rel(path: Path, vault_root: Path) -> str:
    """Compute vault-relative POSIX path without following leaf symlinks."""
    try:
        return path.relative_to(vault_root).as_posix()
    except ValueError:
        return path.resolve().relative_to(vault_root).as_posix()


def _guard_safe_target_file(path: Path, vault_root: Path) -> str:
    """Reject symlinks/junctions and directories at target file paths (fail-closed)."""
    rel = _safe_lexical_rel(path, vault_root)
    if _is_link_or_junction(path):
        raise ValueError(f"Refusing to read or write through symlink/junction: {rel}")
    if path.exists() and path.is_dir():
        raise ValueError(f"Expected file path, but a directory already exists: {rel}")
    # Also check parent ancestors inside vault_root for symlinks/junctions.
    cur = path.parent
    while cur != vault_root and vault_root in cur.parents:
        if _is_link_or_junction(cur):
            raise ValueError(
                f"Refusing to traverse symlink/junction directory: {_safe_lexical_rel(cur, vault_root)}"
            )
        cur = cur.parent
    return rel


def _write_if_allowed(
    path: Path,
    content: str,
    *,
    vault_root: Path,
    force: bool,
    dry_run: bool,
    created: list[str],
    skipped: list[str],
) -> None:
    rel = _guard_safe_target_file(path, vault_root)
    if path.exists() and not force:
        skipped.append(rel)
        return
    if not dry_run:
        atomic_write_text(path, content)
    created.append(rel)


def _write_or_adopt_rule_file(
    path: Path,
    content: str,
    *,
    vault_root: Path,
    adopt: bool,
    force: bool,
    dry_run: bool,
    created: list[str],
    updated: list[str],
    skipped: list[str],
) -> None:
    rel = _guard_safe_target_file(path, vault_root)
    if not path.exists() or force:
        if not dry_run:
            atomic_write_text(path, content)
        created.append(rel)
        return

    if not adopt:
        skipped.append(rel)
        return

    existing_text = path.read_bytes().decode("utf-8-sig")
    merged, action = merge_marked_metis_block(existing_text, content, filename=rel)
    if action == "unchanged":
        skipped.append(rel)
        return
    if not dry_run:
        atomic_write_text(path, merged)
    updated.append(rel)


def _maybe_init_git(vault_root: Path) -> tuple[bool, str | None]:
    if (vault_root / ".git").exists():
        return False, None
    git_bin = shutil.which("git")
    if git_bin is None:
        return False, "Git was requested, but 'git' executable was not found in PATH."
    try:
        proc = subprocess.run(
            [git_bin, "init", "-b", "main"],
            cwd=str(vault_root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            # Fallback for older Git versions without `-b`.
            proc = subprocess.run(
                [git_bin, "init"],
                cwd=str(vault_root),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "unknown error").strip()
            return False, f"git init failed: {err}"
        return True, None
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"git init failed: {exc}"


def initialize_vault(
    vault_root: str | Path,
    answers: OnboardingAnswers,
    *,
    force: bool = False,
    adopt: bool = False,
    dry_run: bool = False,
    scaffold: bool = False,
    agents_template_path: Path | None = None,
) -> InitResult:
    """Create, adopt, or preview-bootstrap a Metis vault non-destructively.

    By default (`scaffold=False`), only core structure and files (`config.toml`,
    `AGENTS.md`, `CLAUDE.md`, and `mind/`) are created on disk while optional
    vault folders (`01-inbox`, `02-projects`, `03-areas`, `04-archive`,
    `stream`, `wiki`, `private`) remain configured in `config.toml` and are
    created on demand when first written. Pass `scaffold=True` (`--scaffold`)
    to pre-create all optional folders and `wiki/index.md` up front.

    When `dry_run=True`, performs ZERO filesystem writes (neither directories,
    files, hooks, nor Git initialization).
    """
    root = Path(vault_root).expanduser().resolve()
    if root.exists() and not root.is_dir():
        raise ValueError(f"Vault root path exists and is not a directory: {root}")
    use_adopt = bool(adopt or answers.adopt)
    use_scaffold = bool(scaffold or answers.scaffold)

    config_path = root / CONFIG_FILENAME
    preserving_existing_config = config_path.is_file() and not force

    discovery = discover_vault_layout(root) if use_adopt else None
    has_obsidian = (
        discovery.has_obsidian
        if discovery is not None
        else ((root / ".obsidian").is_dir() if root.is_dir() else False)
    )
    # Only report newly discovered path mappings when config.toml will be generated.
    discovered_paths = (
        dict(discovery.discovered_mappings)
        if (discovery is not None and not preserving_existing_config)
        else {}
    )

    chosen_paths = answers.paths
    if chosen_paths is None and discovery is not None:
        chosen_paths = discovery.suggested_paths

    created_dirs: list[str] = []
    created_files: list[str] = []
    updated_files: list[str] = []
    skipped_files: list[str] = []
    warnings: list[str] = []

    config_toml = render_default_config_toml(
        vault_name=answers.vault_name,
        language=answers.language,
        assistant_name=answers.assistant_name,
        paths=chosen_paths,
    )

    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)

    _write_if_allowed(
        config_path,
        config_toml,
        vault_root=root,
        force=force,
        dry_run=dry_run,
        created=created_files,
        skipped=skipped_files,
    )

    # Resolve all directories and starter files dynamically from config.toml (or in-memory during dry-run).
    if not dry_run:
        cfg = load_config(root, require_file=True)
    elif preserving_existing_config:
        cfg = load_config(root, require_file=True)
    else:
        cfg = VaultConfig(
            vault_root=root,
            config_path=config_path,
            vault_name=answers.vault_name,
            language=answers.language,
            assistant_name=answers.assistant_name,
            paths=chosen_paths or VaultPaths(),
        )

    vault_dirs: tuple[Path, ...] = (
        (
            cfg.mind_dir,
            cfg.stream_dir,
            cfg.wiki_dir,
            cfg.tasks_dir,
            cfg.inbox_dir,
            cfg.projects_dir,
            cfg.areas_dir,
            cfg.archive_dir,
            cfg.private_dir,
        )
        if use_scaffold
        else (cfg.mind_dir,)
    )
    for directory in vault_dirs:
        if directory.exists():
            if not directory.is_dir():
                raise ValueError(
                    f"Expected directory path, but a non-directory already exists: {_safe_lexical_rel(directory, root)}"
                )
        else:
            if not dry_run:
                directory.mkdir(parents=True, exist_ok=True)
            created_dirs.append(_safe_lexical_rel(directory, root))

    starters = _render_starter_files(
        cfg,
        answers,
        scaffold=use_scaffold,
        agents_template_path=agents_template_path,
    )
    rule_targets = {(root / "AGENTS.md").resolve(), (root / "CLAUDE.md").resolve()}
    for file_path, content in starters.items():
        if file_path.resolve() in rule_targets:
            _write_or_adopt_rule_file(
                file_path,
                content,
                vault_root=root,
                adopt=use_adopt,
                force=force,
                dry_run=dry_run,
                created=created_files,
                updated=updated_files,
                skipped=skipped_files,
            )
        else:
            _write_if_allowed(
                file_path,
                content,
                vault_root=root,
                force=force,
                dry_run=dry_run,
                created=created_files,
                skipped=skipped_files,
            )

    installed_hooks: list[str] = []
    if answers.adapters:
        if dry_run:
            installed_hooks = _planned_hook_paths(root, answers.adapters)
        else:
            written_hooks = install_hooks(
                root,
                adapters=answers.adapters,
                python_cmd=answers.python_cmd,
            )
            installed_hooks = [
                p.resolve().relative_to(root).as_posix() for p in written_hooks
            ]

    git_initialized = False
    if answers.init_git:
        _write_if_allowed(
            root / ".gitignore",
            _render_vault_gitignore(),
            vault_root=root,
            force=force,
            dry_run=dry_run,
            created=created_files,
            skipped=skipped_files,
        )
        if dry_run:
            git_initialized = not (root / ".git").exists()
        else:
            git_initialized, git_warn = _maybe_init_git(root)
            if git_warn:
                warnings.append(git_warn)

    if not dry_run:
        try:
            index_vault(cfg)
        except (PermissionError, OSError, sqlite3.Error) as exc:
            warnings.append(
                f"Could not build search index at {cfg.search_db_path} ({exc}). "
                f"The index will auto-build on the next SessionStart hook, or run "
                f"'metis index --vault {root}' from your terminal."
            )

    return InitResult(
        vault_root=str(root),
        config_path=str(config_path),
        created_dirs=tuple(created_dirs),
        created_files=tuple(created_files),
        updated_files=tuple(updated_files),
        skipped_files=tuple(skipped_files),
        installed_hooks=tuple(installed_hooks),
        git_initialized=git_initialized,
        warnings=tuple(warnings),
        dry_run=dry_run,
        adopt=use_adopt,
        scaffold=use_scaffold,
        discovered_paths=discovered_paths,
        has_obsidian=has_obsidian,
    )


def format_init_result(result: InitResult) -> str:
    """Render a concise human-readable summary for `metis init` (including `--adopt` / `--dry-run`)."""
    lines: list[str] = []
    if result.dry_run:
        mode = "Adopt" if result.adopt else "Init"
        lines.append(f"[DRY RUN — no files were written] Metis Vault {mode} -> {result.vault_root}")
    else:
        verb = "Adopted existing" if result.adopt else "Initialized"
        lines.append(f"{verb} Metis vault at {result.vault_root}")

    if result.adopt:
        obs_note = "yes (.obsidian preserved untouched)" if result.has_obsidian else "no"
        lines.append(f"Obsidian vault detected: {obs_note}")
        if result.discovered_paths:
            mapped = ", ".join(f"{slot}->{folder}" for slot, folder in result.discovered_paths.items())
            lines.append(f"Discovered path mappings: {mapped}")

    if result.dry_run:
        lines.append(
            f"Would create {len(result.created_dirs)} dir(s), "
            f"{len(result.created_files)} file(s), "
            f"update {len(result.updated_files)} file(s) (marked block), "
            f"preserve {len(result.skipped_files)} existing file(s)."
        )
    else:
        parts = [
            f"Created {len(result.created_dirs)} dir(s)",
            f"{len(result.created_files)} file(s)",
        ]
        if result.updated_files:
            parts.append(f"updated {len(result.updated_files)} file(s) (marked block)")
        parts.append(f"skipped {len(result.skipped_files)} existing file(s).")
        lines.append(", ".join(parts))

    if result.dry_run:
        if result.created_dirs:
            lines.append(f"  Dirs to create: {', '.join(result.created_dirs)}")
        if result.created_files:
            lines.append(f"  Files to create: {', '.join(result.created_files)}")
        if result.updated_files:
            lines.append(f"  Files to update (marked block): {', '.join(result.updated_files)}")
        if result.skipped_files:
            lines.append(f"  Files preserved untouched: {', '.join(result.skipped_files)}")
        if result.installed_hooks:
            lines.append(f"  Adapter configs to write: {', '.join(result.installed_hooks)}")
        if result.git_initialized:
            lines.append("  Git repository: would initialize")
    else:
        if result.updated_files:
            lines.append(f"Updated (marked block): {', '.join(result.updated_files)}")
        if result.installed_hooks:
            lines.append(f"Installed hooks: {', '.join(result.installed_hooks)}")
        if result.git_initialized:
            lines.append("Initialized Git repository.")

    return "\n".join(lines)


def _prompt(
    question: str,
    *,
    default: str = "",
    input_fn: Callable[[str], str],
) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input_fn(f"{question}{suffix}: ").strip()
    except EOFError:
        return default
    return answer or default


def _prompt_bool(
    question: str,
    *,
    default: bool = False,
    input_fn: Callable[[str], str],
) -> bool:
    hint = "Y/n" if default else "y/N"
    raw = _prompt(f"{question} ({hint})", default="", input_fn=input_fn).lower()
    if not raw:
        return default
    return raw in ("y", "yes", "e", "evet", "true", "1")


def collect_interactive_answers(
    vault_root: str | Path,
    *,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    explicit_adapters: tuple[str, ...] | None = None,
    adopt: bool = False,
    scaffold: bool = False,
    python_cmd: str | None = None,
    init_git_default: bool = False,
    default_vault_name: str | None = None,
    default_assistant_name: str = DEFAULT_ASSISTANT_NAME,
    default_language: str = DEFAULT_LANGUAGE,
    default_user_name: str = "",
    default_focus: str = "",
    default_style: str = "",
) -> OnboardingAnswers:
    """Run a short guided onboarding interview in the terminal."""
    root = Path(vault_root).expanduser().resolve()
    vault_name_default = default_vault_name or root.name or "MyBrain"

    discovery = discover_vault_layout(root) if adopt else None
    mode_label = "Adopt" if adopt else "Onboarding"
    print_fn(f"Metis Vault {mode_label} -> {root}")
    if discovery is not None and discovery.discovered_mappings:
        mapped = ", ".join(
            f"{slot}->{folder}" for slot, folder in discovery.discovered_mappings.items()
        )
        print_fn(f"Discovered existing folders: {mapped}")

    vault_name = _prompt("Vault name", default=vault_name_default, input_fn=input_fn)
    assistant_name = _prompt(
        "Assistant name (optional)",
        default=default_assistant_name,
        input_fn=input_fn,
    )
    language = _prompt("Primary note language (e.g. en, tr)", default=default_language, input_fn=input_fn)
    user_name = _prompt("Your name (optional)", default=default_user_name, input_fn=input_fn)
    raw_focus = _prompt("Focus areas (comma-separated, optional)", default=default_focus, input_fn=input_fn)
    focus_areas = tuple(part.strip() for part in raw_focus.split(",") if part.strip())
    style = _prompt("Communication style preference (optional)", default=default_style, input_fn=input_fn)

    if explicit_adapters is not None:
        adapters = explicit_adapters
    else:
        raw_adapters = _prompt(
            "Install hooks for adapters (antigravity, claude, codex, hermes, all, none)",
            default="antigravity",
            input_fn=input_fn,
        ).lower()
        tokens = [tok.strip() for tok in raw_adapters.replace(",", " ").split() if tok.strip()]
        if not tokens or "none" in tokens or "no" in tokens:
            adapters = ()
        elif "all" in tokens:
            adapters = INSTALLABLE_ADAPTERS
        else:
            unknown = [tok for tok in tokens if tok not in INSTALLABLE_ADAPTERS]
            if unknown:
                print_fn(f"Ignoring unknown adapter(s): {', '.join(unknown)}")
            parsed = [tok for tok in tokens if tok in INSTALLABLE_ADAPTERS]
            adapters = tuple(dict.fromkeys(parsed))

    init_git = _prompt_bool(
        "Initialize Git repository for sync?",
        default=init_git_default,
        input_fn=input_fn,
    )

    return OnboardingAnswers(
        vault_name=vault_name,
        assistant_name=assistant_name,
        language=language,
        user_name=user_name,
        focus_areas=focus_areas,
        communication_style=style,
        adapters=adapters,
        init_git=init_git,
        paths=discovery.suggested_paths if discovery is not None else None,
        python_cmd=python_cmd,
        adopt=adopt,
        scaffold=scaffold,
    )
