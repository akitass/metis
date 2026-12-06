"""Hard privacy boundary for Metis.

Invariant:
Notes inside `private/` (or any path configured via `paths.private` /
`privacy.exclude_paths`) and notes whose YAML frontmatter contains
`visibility: private` MUST NEVER enter hooks, context injection, search
indices (SQLite FTS5), `lint`, or distillation.

All checks fail closed on unreadable files or paths escaping the vault root.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

from metis.config import VaultConfig
from metis.frontmatter import parse_frontmatter


def _is_same_or_child(candidate: Path, parent: Path) -> bool:
    """Return True if `candidate` equals `parent` or resides inside it."""
    try:
        candidate.relative_to(parent)
        return True
    except ValueError:
        return False


def _norm_path(path: Path) -> Path:
    """Normalize path case/separators without following symlinks."""
    return Path(os.path.normcase(os.path.normpath(str(path))))


class PrivacyGuard:
    """Enforces the vault privacy boundary across all engine subsystems."""

    def __init__(self, config: VaultConfig) -> None:
        self._config = config
        self._vault_root_resolved = config.vault_root.resolve()
        self._vault_root_norm = _norm_path(self._vault_root_resolved)
        self._private_resolved = tuple(p.resolve() for p in config.private_paths)
        self._private_norm = tuple(_norm_path(p) for p in self._private_resolved)
        self._private_values = frozenset(
            {"private", *(v.strip().lower() for v in config.privacy.private_visibility_values)}
        )

    @property
    def config(self) -> VaultConfig:
        return self._config

    def is_within_vault(self, path: str | Path) -> bool:
        """Return True if `path` resolves inside `vault_root`."""
        try:
            resolved = Path(path).resolve()
        except OSError:
            return False
        return _is_same_or_child(resolved, self._vault_root_resolved)

    def is_hidden_path(self, path: str | Path) -> bool:
        """Return True if any vault-relative component starts with '.' (e.g. `.obsidian`, `.git`)."""
        try:
            resolved = Path(path).resolve()
            rel = resolved.relative_to(self._vault_root_resolved)
        except (OSError, ValueError):
            return True
        return any(part.startswith(".") for part in rel.parts)

    def _reanchor_to_vault_root(self, candidate: Path) -> Path | None:
        """Re-anchor an absolute path whose ancestor is an OS alias of `vault_root`.

        Handles OS-level path aliases above the vault (such as macOS `/var` ->
        `/private/var` or Windows 8.3 short paths like `RUNNER~1` -> `runneradmin`)
        without resolving symlinks inside the vault itself.
        """
        norm = _norm_path(candidate)
        if _is_same_or_child(norm, self._vault_root_norm):
            rel = norm.relative_to(self._vault_root_norm)
            return self._vault_root_resolved / rel

        for ancestor in (candidate, *candidate.parents):
            try:
                anc_resolved = ancestor.resolve()
            except OSError:
                continue
            if anc_resolved == self._vault_root_resolved:
                rel = candidate.relative_to(ancestor)
                return self._vault_root_resolved / rel
        return None

    def is_private_path(self, path: str | Path) -> bool:
        """Return True if `path` is inside a private path or escapes the vault.

        Checks both the lexical path (catches symlinks placed inside `private/`)
        and the resolved target path (catches symlinks inside `wiki/` pointing
        into `private/` or outside the vault).
        """
        raw = Path(path)
        if raw.is_absolute():
            lexical_abs = self._reanchor_to_vault_root(raw)
            if lexical_abs is None:
                return True
        else:
            lexical_abs = self._vault_root_resolved / raw
        lexical_norm = _norm_path(lexical_abs)

        # Reject paths that lexically escape the vault.
        if not _is_same_or_child(lexical_norm, self._vault_root_norm):
            return True

        # Check lexical path against private directories/files.
        for priv_norm in self._private_norm:
            if _is_same_or_child(lexical_norm, priv_norm):
                return True

        # Check resolved path (follows symlinks) against vault root & private paths.
        try:
            resolved = lexical_abs.resolve()
        except OSError:
            return True

        if not _is_same_or_child(resolved, self._vault_root_resolved):
            reanchored_resolved = self._reanchor_to_vault_root(resolved)
            if reanchored_resolved is None:
                return True
            resolved = reanchored_resolved

        for priv_resolved in self._private_resolved:
            if _is_same_or_child(resolved, priv_resolved):
                return True

        return False

    def is_private_text(self, text: str) -> bool:
        """Return True if Markdown text declares private visibility in frontmatter."""
        fm = parse_frontmatter(text)
        if not fm.has_frontmatter:
            return False

        visibility = fm.data.get("visibility")
        if isinstance(visibility, str):
            return visibility.strip().lower() in self._private_values
        if isinstance(visibility, list):
            return any(
                isinstance(item, str) and item.strip().lower() in self._private_values
                for item in visibility
            )
        return False

    def is_private_file(self, path: str | Path) -> bool:
        """Return True if `path` is private by location, frontmatter, or unreadable."""
        target = Path(path)
        if self.is_private_path(target):
            return True

        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            # Fail closed: unreadable or binary files never enter engine pipelines.
            return True

        return self.is_private_text(text)

    def read_public_text(self, path: str | Path) -> str | None:
        """Read UTF-8 text of a file only if it passes all privacy checks; else None."""
        target = Path(path)
        if self.is_private_path(target):
            return None

        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

        if self.is_private_text(text):
            return None
        return text

    def iter_public_markdown(self, directory: str | Path | None = None) -> Iterator[Path]:
        """Yield sorted public `.md` files inside `directory` (defaults to `vault_root`).

        Prunes hidden dot-directories (`.git`, `.obsidian`, `.trash`, etc.) and
        all configured private directories before descending into them.
        """
        if directory is None:
            start_raw = self._vault_root_resolved
        else:
            d = Path(directory)
            start_raw = d if d.is_absolute() else (self._vault_root_resolved / d)

        if self.is_private_path(start_raw):
            return

        start = start_raw.resolve()
        if not start.is_dir() or self.is_hidden_path(start):
            return

        for dirpath, dirnames, filenames in os.walk(start, followlinks=False):
            current = Path(dirpath)
            # Prune hidden and private subdirectories in-place.
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                if dname.startswith("."):
                    continue
                subdir = current / dname
                if self.is_private_path(subdir):
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                if not fname.lower().endswith(".md"):
                    continue
                fpath = current / fname
                if self.is_private_file(fpath):
                    continue
                yield fpath
