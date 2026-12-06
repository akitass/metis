"""Optimistic-locking, privacy-enforced Markdown note reader and writer for Metis.

Design invariants:
- Pure Python 3.11+ standard library only; strict UTF-8 and raw-byte SHA-256 locking.
- Single atomic I/O base: delegates all writes to `metis._io` (`atomic_create_bytes`,
  `atomic_write_bytes`).
- Fail-closed privacy and path safety across read, create, and edit:
  rejects `..` traversal, external/drive-relative paths, NUL/control bytes,
  hidden files/directories (lexical and symlink-resolved), symlinks escaping
  the vault or targeting private/hidden paths, non-`.md` files, directories,
  and any path or frontmatter blocked by `PrivacyGuard`.
- Write boundary: protected core mind files (`profile`, `decisions` via
  `metis.distill.is_protected_distill_target`) cannot be created or edited
  unless `allow_protected=True` is explicitly provided.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from metis._io import atomic_create_bytes, atomic_write_bytes, rel_posix
from metis.config import VaultConfig
from metis.distill import is_protected_distill_target
from metis.privacy import PrivacyGuard, _is_same_or_child

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class ConflictError(ValueError):
    """Raised when an optimistic-locking SHA-256 precondition fails on edit."""

    def __init__(
        self,
        path: str,
        expected_sha256: str,
        current_sha256: str,
        message: str | None = None,
    ) -> None:
        self.path = path
        self.expected_sha256 = expected_sha256
        self.current_sha256 = current_sha256
        detail = message or (
            f"Conflict editing '{path}': expected sha256 {expected_sha256}, "
            f"but current file has {current_sha256}. Re-read the note and retry."
        )
        super().__init__(detail)


class ProtectedNoteError(ValueError):
    """Raised when attempting to write a protected core mind file without approval."""

    def __init__(self, path: str, message: str | None = None) -> None:
        self.path = path
        detail = message or (
            f"Note '{path}' is a protected core mind file (profile/decisions). "
            "Queue updates via 'metis distill propose' and approve with "
            "'metis proposals approve', or pass allow_protected=True / --allow-protected."
        )
        super().__init__(detail)


@dataclass(frozen=True)
class NoteReadResult:
    """Result of reading a validated public Markdown note."""

    path: str
    content: str
    sha256: str
    size_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "content": self.content,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class NoteWriteResult:
    """Result of creating or editing a validated public Markdown note."""

    path: str
    action: str  # "create" or "edit"
    sha256: str
    previous_sha256: str | None
    size_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "action": self.action,
            "sha256": self.sha256,
            "previous_sha256": self.previous_sha256,
            "size_bytes": self.size_bytes,
        }


def _is_link_or_junction(path: Path) -> bool:
    is_junc = getattr(path, "is_junction", None)
    return path.is_symlink() or (callable(is_junc) and bool(is_junc()))


def _resolve_safe(path: Path, *, label: str | Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Cannot safely resolve note path: {label!r}") from exc


def _extract_relative_parts(vault_root: Path, note_path: str | Path) -> tuple[str, ...]:
    if not isinstance(note_path, (str, Path)):
        raise ValueError("Note path must be a string or Path.")

    raw = str(note_path)
    if "\x00" in raw or "\r" in raw or "\n" in raw:
        raise ValueError("Note path contains invalid control characters.")

    stripped = raw.strip()
    if not stripped:
        raise ValueError("Note path must be a non-empty string.")

    cleaned = stripped.replace("\\", "/")
    if cleaned == "." or cleaned.endswith("/") or cleaned.endswith("/."):
        raise ValueError(f"Note path must name a Markdown file, got: {note_path!r}")

    raw_path = Path(stripped)
    if raw_path.is_absolute():
        slash_segs = [seg for seg in cleaned.split("/") if seg != ""]
        if ".." in raw_path.parts or ".." in slash_segs:
            raise ValueError(f"Note path must not contain '..': {note_path!r}")

        rel_parts: tuple[str, ...] | None = None
        try:
            rel_parts = raw_path.relative_to(vault_root).parts
        except ValueError:
            # Handle OS parent aliases above `vault_root` (e.g. macOS /var -> /private/var
            # or Windows 8.3 short paths) without allowing external symlinks into the vault.
            for ancestor in raw_path.parents:
                try:
                    if not _is_link_or_junction(ancestor) and ancestor.resolve() == vault_root:
                        rel_parts = raw_path.relative_to(ancestor).parts
                        break
                except (OSError, RuntimeError):
                    continue

        if not rel_parts:
            raise ValueError(f"Note path must reside strictly inside the vault root: {note_path!r}")
        return rel_parts

    # Reject drive-relative ("C:foo.md"), root-relative ("/foo.md", "\\foo.md"),
    # and anchored non-absolute paths across all platforms.
    if (
        raw_path.drive
        or raw_path.root
        or raw_path.anchor
        or PureWindowsPath(cleaned).drive
        or cleaned.startswith("/")
    ):
        raise ValueError(f"Note path must be vault-relative, got: {note_path!r}")

    raw_segs = [seg for seg in cleaned.split("/") if seg != ""]
    if ".." in raw_segs:
        raise ValueError(f"Note path must not contain '..': {note_path!r}")

    while raw_segs and raw_segs[0] == ".":
        raw_segs.pop(0)

    rel_parts = tuple(seg for seg in raw_segs if seg != ".")
    if not rel_parts:
        raise ValueError(f"Note path must name a Markdown file, got: {note_path!r}")
    return rel_parts


def resolve_note_path(
    config: VaultConfig,
    note_path: str | Path,
    *,
    must_exist: bool,
) -> Path:
    """Validate and resolve a public Markdown note path strictly inside `vault_root`."""
    vault_root = _resolve_safe(config.vault_root, label=config.vault_root)
    rel_parts = _extract_relative_parts(vault_root, note_path)

    if any(part.startswith(".") for part in rel_parts):
        raise ValueError(f"Note path cannot access hidden files or directories: {note_path!r}")
    if any(part.endswith((".", " ")) for part in rel_parts):
        raise ValueError(f"Note path segments cannot end with '.' or whitespace: {note_path!r}")
    if any(":" in part for part in rel_parts):
        raise ValueError(f"Note path segments cannot contain ':': {note_path!r}")

    filename = rel_parts[-1]
    if not filename.lower().endswith(".md") or filename.lower() == ".md":
        raise ValueError(f"Only '.md' Markdown files are allowed, got: {note_path!r}")

    guard = PrivacyGuard(config)
    lexical_target = vault_root.joinpath(*rel_parts)
    if guard.is_private_path(lexical_target):
        raise ValueError(f"Note path resolves inside a private path: {note_path!r}")

    # Walk every parent directory component (including non-existent subtrees during create)
    # to block symlinks escaping `vault_root` or targeting hidden/private directories.
    current = vault_root
    for dir_part in rel_parts[:-1]:
        current = current / dir_part
        if _is_link_or_junction(current):
            resolved_dir = _resolve_safe(current, label=note_path)
            if not current.exists():
                raise ValueError(f"Note path traverses a dangling symlink: {note_path!r}")
            if not _is_same_or_child(resolved_dir, vault_root) or resolved_dir == vault_root:
                raise ValueError(f"Note path traverses a symlink escaping the vault: {note_path!r}")
            if guard.is_hidden_path(resolved_dir):
                raise ValueError(f"Note path traverses a symlink into a hidden directory: {note_path!r}")
            if guard.is_private_path(resolved_dir):
                raise ValueError(f"Note path traverses a symlink into a private directory: {note_path!r}")
        if current.exists() and not current.is_dir():
            raise ValueError(f"Parent path component is not a directory: {note_path!r}")

    resolved_target = _resolve_safe(lexical_target, label=note_path)
    if not _is_same_or_child(resolved_target, vault_root):
        reanchored = guard._reanchor_to_vault_root(resolved_target)
        if reanchored is not None:
            resolved_target = reanchored
    if not _is_same_or_child(resolved_target, vault_root) or resolved_target == vault_root:
        raise ValueError(f"Note path escapes the vault root: {note_path!r}")
    if guard.is_hidden_path(resolved_target):
        raise ValueError(f"Note path resolves inside a hidden path: {note_path!r}")
    if guard.is_private_path(resolved_target):
        raise ValueError(f"Note path resolves inside a private path: {note_path!r}")
    if not resolved_target.name.lower().endswith(".md") or resolved_target.name.startswith("."):
        raise ValueError(f"Only '.md' Markdown files are allowed, got: {note_path!r}")

    if resolved_target.exists():
        if resolved_target.is_dir() or lexical_target.is_dir():
            raise ValueError(f"Note path points to a directory, expected a Markdown file: {note_path!r}")
        if not resolved_target.is_file():
            raise ValueError(f"Note path is not a regular file: {note_path!r}")
        if guard.is_private_file(resolved_target):
            raise ValueError(f"Note is private or unreadable UTF-8: {note_path!r}")
        return resolved_target

    if must_exist:
        raise FileNotFoundError(f"Note not found: {note_path!r}")

    if _is_link_or_junction(lexical_target):
        # Preserve symlink path anchored at its resolved parent so `create_note`
        # detects `_is_link_or_junction()` and fails closed with `FileExistsError`.
        return _resolve_safe(lexical_target.parent, label=note_path) / lexical_target.name

    return resolved_target


def read_note(config: VaultConfig, note_path: str | Path) -> NoteReadResult:
    """Read a validated public Markdown note with exact raw-byte SHA-256 and line endings."""
    target = resolve_note_path(config, note_path, must_exist=True)
    raw_bytes = target.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    content = raw_bytes.decode("utf-8")

    if PrivacyGuard(config).is_private_text(content):
        raise ValueError(f"Note is private: {note_path!r}")

    return NoteReadResult(
        path=rel_posix(target, config.vault_root),
        content=content,
        sha256=sha256,
        size_bytes=len(raw_bytes),
    )


def _is_protected_note(config: VaultConfig, target: Path) -> bool:
    """Case-insensitive protection check covering Windows and case-insensitive macOS APFS."""
    if is_protected_distill_target(config, target):
        return True
    try:
        root = config.vault_root.resolve()
        target_rel = target.resolve().relative_to(root).as_posix().lower()
        protected_rels = (
            config.profile_file.resolve().relative_to(root).as_posix().lower(),
            config.decisions_file.resolve().relative_to(root).as_posix().lower(),
        )
        return target_rel in protected_rels
    except (OSError, ValueError):
        return False


def _lexical_rel_posix(path: Path, vault_root: Path) -> str:
    try:
        return path.relative_to(vault_root.resolve()).as_posix()
    except ValueError:
        return rel_posix(path, vault_root)


def create_note(
    config: VaultConfig,
    note_path: str | Path,
    content: str,
    *,
    allow_protected: bool = False,
) -> NoteWriteResult:
    """Create a brand-new public Markdown note atomically without overwriting existing files."""
    if not isinstance(content, str):
        raise ValueError("Note content must be a string.")

    target = resolve_note_path(config, note_path, must_exist=False)
    is_link = _is_link_or_junction(target)
    rel_path = _lexical_rel_posix(target, config.vault_root) if is_link else rel_posix(target, config.vault_root)

    if not allow_protected and _is_protected_note(config, target):
        raise ProtectedNoteError(rel_path)

    if target.exists() or is_link:
        raise FileExistsError(f"Note already exists: {rel_path}")

    if PrivacyGuard(config).is_private_text(content):
        raise ValueError("Cannot create a note with private visibility via the public note writer.")

    data = content.encode("utf-8")
    expected_sha256 = hashlib.sha256(data).hexdigest()

    atomic_create_bytes(target, data)

    written_bytes = target.read_bytes()
    new_sha256 = hashlib.sha256(written_bytes).hexdigest()
    if new_sha256 != expected_sha256:
        raise OSError(f"Failed to verify atomic creation of {target}.")

    return NoteWriteResult(
        path=rel_path,
        action="create",
        sha256=new_sha256,
        previous_sha256=None,
        size_bytes=len(written_bytes),
    )


def edit_note(
    config: VaultConfig,
    note_path: str | Path,
    *,
    expected_sha256: str,
    content: str | None = None,
    old_text: str | None = None,
    new_text: str | None = None,
    allow_protected: bool = False,
) -> NoteWriteResult:
    """Edit an existing public Markdown note using SHA-256 optimistic locking."""
    if not isinstance(expected_sha256, str):
        raise ValueError("expected_sha256 must be a 64-character hex SHA-256 string.")
    expected_norm = expected_sha256.strip().lower()
    if not _SHA256_HEX_RE.match(expected_norm):
        raise ValueError("expected_sha256 must be a valid 64-character hex SHA-256 string.")

    if content is not None:
        if old_text is not None or new_text is not None:
            raise ValueError("Specify either 'content' or both 'old_text' and 'new_text', not both.")
        if not isinstance(content, str):
            raise ValueError("Note content must be a string.")
    else:
        if old_text is None or new_text is None:
            raise ValueError("Must provide either 'content' or both 'old_text' and 'new_text'.")
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            raise ValueError("old_text and new_text must be strings.")
        if old_text == "":
            raise ValueError("old_text must be a non-empty string.")

    target = resolve_note_path(config, note_path, must_exist=True)
    rel_path = rel_posix(target, config.vault_root)

    if not allow_protected and _is_protected_note(config, target):
        raise ProtectedNoteError(rel_path)

    current_bytes = target.read_bytes()
    current_sha256 = hashlib.sha256(current_bytes).hexdigest()
    current_text = current_bytes.decode("utf-8")

    if PrivacyGuard(config).is_private_text(current_text):
        raise ValueError(f"Note is private: {note_path!r}")

    if current_sha256 != expected_norm:
        raise ConflictError(
            path=rel_path,
            expected_sha256=expected_norm,
            current_sha256=current_sha256,
        )

    if content is not None:
        updated_text = content
    else:
        assert old_text is not None and new_text is not None
        exact_count = current_text.count(old_text)
        if exact_count == 1:
            effective_new = (
                new_text.replace("\n", "\r\n")
                if "\r\n" in current_text and "\r\n" not in new_text and "\n" in new_text
                else new_text
            )
            updated_text = current_text.replace(old_text, effective_new, 1)
        elif exact_count > 1:
            raise ValueError(
                f"old_text matched {exact_count} times; provide more surrounding context."
            )
        elif "\r\n" in current_text and "\r\n" not in old_text and "\n" in old_text:
            crlf_old = old_text.replace("\n", "\r\n")
            crlf_count = current_text.count(crlf_old)
            if crlf_count == 1:
                crlf_new = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
                updated_text = current_text.replace(crlf_old, crlf_new, 1)
            elif crlf_count > 1:
                raise ValueError(
                    f"old_text matched {crlf_count} times; provide more surrounding context."
                )
            else:
                raise ValueError("old_text not found in note.")
        else:
            raise ValueError("old_text not found in note.")

    if PrivacyGuard(config).is_private_text(updated_text):
        raise ValueError("Cannot write private visibility frontmatter via the public note writer.")

    updated_bytes = updated_text.encode("utf-8")
    expected_written_sha256 = hashlib.sha256(updated_bytes).hexdigest()

    atomic_write_bytes(target, updated_bytes)

    written_bytes = target.read_bytes()
    new_sha256 = hashlib.sha256(written_bytes).hexdigest()
    if new_sha256 != expected_written_sha256:
        raise OSError(f"Failed to verify atomic write to {target}.")

    return NoteWriteResult(
        path=rel_path,
        action="edit",
        sha256=new_sha256,
        previous_sha256=current_sha256,
        size_bytes=len(written_bytes),
    )
