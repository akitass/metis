"""Guided vault onboarding and non-destructive bootstrap (`metis init`).

Creates `config.toml`, resolves all directories strictly from config, writes
minimal starter files for `mind/`, `wiki/index.md`, and vault-level
`AGENTS.md` / `CLAUDE.md` (loaded from `metis/templates/vault_agents.md`),
optionally installs Antigravity/Claude Code hooks, and keeps Git strictly
optional for non-technical users.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
from typing import Any

from metis.adapters import INSTALLABLE_ADAPTERS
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

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
VAULT_AGENTS_TEMPLATE_PATH = TEMPLATE_DIR / "vault_agents.md"
VAULT_CLAUDE_TEMPLATE_PATH = TEMPLATE_DIR / "vault_claude.md"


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


@dataclass(frozen=True)
class InitResult:
    """Structured summary of vault initialization."""

    vault_root: str
    config_path: str
    created_dirs: tuple[str, ...] = ()
    created_files: tuple[str, ...] = ()
    skipped_files: tuple[str, ...] = ()
    installed_hooks: tuple[str, ...] = ()
    git_initialized: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vault_root": self.vault_root,
            "config_path": self.config_path,
            "created_dirs": list(self.created_dirs),
            "created_files": list(self.created_files),
            "skipped_files": list(self.skipped_files),
            "installed_hooks": list(self.installed_hooks),
            "git_initialized": self.git_initialized,
            "warnings": list(self.warnings),
        }


def render_vault_agents_markdown(
    config: VaultConfig,
    *,
    template_path: Path | None = None,
) -> str:
    """Render the vault-level `AGENTS.md` / `CLAUDE.md` from the template file."""
    tpl_file = template_path or VAULT_AGENTS_TEMPLATE_PATH
    raw_template = tpl_file.read_text(encoding="utf-8")
    tpl = Template(raw_template)
    return tpl.safe_substitute(
        vault_name=config.vault_name,
        assistant_name=config.assistant_name,
        language=config.language,
        mind_dir=config.paths.mind,
        stream_dir=config.paths.stream,
        wiki_dir=config.paths.wiki,
        inbox_dir=config.paths.inbox,
        projects_dir=config.paths.projects,
        areas_dir=config.paths.areas,
        archive_dir=config.paths.archive,
        private_dir=config.paths.private,
        profile_file=config.mind_files.profile,
        memory_file=config.mind_files.memory,
        decisions_file=config.mind_files.decisions,
        state_file=config.mind_files.state,
        proposals_file=config.mind_files.proposals,
        wiki_index_file=f"{config.paths.wiki}/{config.wiki_files.index}",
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
    agents_template_path: Path | None = None,
) -> dict[Path, str]:
    agents_md = render_vault_agents_markdown(config, template_path=agents_template_path)
    claude_md = render_vault_claude_markdown()
    root = config.vault_root.resolve()
    return {
        config.profile_file: _render_profile_markdown(answers),
        config.memory_file: "# Long-Term Memory\n\n<!-- Distilled, token-bounded facts live here. -->\n",
        config.decisions_file: "# Decisions\n\n<!-- Durable architectural, project, and personal decisions. -->\n",
        config.state_file: "# Active State\n\n<!-- Rolling cross-session handoff and current focus. -->\n",
        config.proposals_file: "# Pending Proposals\n\n<!-- Proposed updates to profile.md or decisions.md awaiting user approval. -->\n",
        config.wiki_index_file: "# Wiki Index\n\n<!-- Catalog of compiled wiki pages. -->\n",
        root / "AGENTS.md": agents_md,
        root / "CLAUDE.md": claude_md,
    }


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


def _write_if_allowed(
    path: Path,
    content: str,
    *,
    vault_root: Path,
    force: bool,
    created: list[str],
    skipped: list[str],
) -> None:
    rel = path.resolve().relative_to(vault_root).as_posix()
    if path.exists() and not force:
        skipped.append(rel)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    created.append(rel)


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
    agents_template_path: Path | None = None,
) -> InitResult:
    """Create or bootstrap a Metis vault non-destructively."""
    root = Path(vault_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)

    created_dirs: list[str] = []
    created_files: list[str] = []
    skipped_files: list[str] = []
    warnings: list[str] = []

    config_path = root / CONFIG_FILENAME
    config_toml = render_default_config_toml(
        vault_name=answers.vault_name,
        language=answers.language,
        assistant_name=answers.assistant_name,
        paths=answers.paths,
    )
    _write_if_allowed(
        config_path,
        config_toml,
        vault_root=root,
        force=force,
        created=created_files,
        skipped=skipped_files,
    )

    # Resolve all directories and starter files dynamically from config.toml.
    cfg = load_config(root, require_file=True)

    vault_dirs = (
        cfg.mind_dir,
        cfg.stream_dir,
        cfg.wiki_dir,
        cfg.inbox_dir,
        cfg.projects_dir,
        cfg.areas_dir,
        cfg.archive_dir,
        cfg.private_dir,
    )
    for directory in vault_dirs:
        if not directory.exists():
            directory.mkdir(parents=True, exist_ok=True)
            created_dirs.append(directory.resolve().relative_to(root).as_posix())

    starters = _render_starter_files(
        cfg,
        answers,
        agents_template_path=agents_template_path,
    )
    for file_path, content in starters.items():
        _write_if_allowed(
            file_path,
            content,
            vault_root=root,
            force=force,
            created=created_files,
            skipped=skipped_files,
        )

    installed_hooks: list[str] = []
    if answers.adapters:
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
            created=created_files,
            skipped=skipped_files,
        )
        git_initialized, git_warn = _maybe_init_git(root)
        if git_warn:
            warnings.append(git_warn)

    return InitResult(
        vault_root=str(root),
        config_path=str(config_path),
        created_dirs=tuple(created_dirs),
        created_files=tuple(created_files),
        skipped_files=tuple(skipped_files),
        installed_hooks=tuple(installed_hooks),
        git_initialized=git_initialized,
        warnings=tuple(warnings),
    )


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
) -> OnboardingAnswers:
    """Run a short guided onboarding interview in the terminal."""
    root = Path(vault_root).expanduser().resolve()
    default_vault_name = root.name or "MyBrain"

    print_fn(f"Metis Vault Onboarding -> {root}")
    vault_name = _prompt("Vault name", default=default_vault_name, input_fn=input_fn)
    assistant_name = _prompt(
        "Assistant name (optional)",
        default=DEFAULT_ASSISTANT_NAME,
        input_fn=input_fn,
    )
    language = _prompt("Primary note language (e.g. en, tr)", default=DEFAULT_LANGUAGE, input_fn=input_fn)
    user_name = _prompt("Your name (optional)", default="", input_fn=input_fn)
    raw_focus = _prompt("Focus areas (comma-separated, optional)", default="", input_fn=input_fn)
    focus_areas = tuple(part.strip() for part in raw_focus.split(",") if part.strip())
    style = _prompt("Communication style preference (optional)", default="", input_fn=input_fn)

    raw_adapters = _prompt(
        "Install hooks for adapters (antigravity, claude, codex, hermes, all, none)",
        default="antigravity",
        input_fn=input_fn,
    ).lower()
    tokens = [tok.strip() for tok in raw_adapters.replace(",", " ").split() if tok.strip()]
    if not tokens or "none" in tokens or "no" in tokens:
        adapters: tuple[str, ...] = ()
    elif "all" in tokens:
        adapters = INSTALLABLE_ADAPTERS
    else:
        parsed = [tok for tok in tokens if tok in INSTALLABLE_ADAPTERS]
        adapters = tuple(dict.fromkeys(parsed))

    init_git = _prompt_bool("Initialize Git repository for sync?", default=False, input_fn=input_fn)

    return OnboardingAnswers(
        vault_name=vault_name,
        assistant_name=assistant_name,
        language=language,
        user_name=user_name,
        focus_areas=focus_areas,
        communication_style=style,
        adapters=adapters,
        init_git=init_git,
    )
