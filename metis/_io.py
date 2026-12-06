"""Internal atomic I/O and Markdown structure helpers for Metis."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")


def rel_posix(path: Path, root: Path) -> str:
    """Return `path` relative to `root` using forward slashes."""
    return path.resolve().relative_to(root.resolve()).as_posix()


def atomic_write_text(path: Path, content: str) -> None:
    """Write UTF-8 text atomically using a same-directory temp file + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _write_temp_bytes(path: Path, data: bytes) -> Path:
    """Write and fsync `data` into a same-directory temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        return tmp_path
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write raw bytes atomically using a same-directory temp file + `os.replace`."""
    tmp_path = _write_temp_bytes(path, data)
    try:
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _is_link_or_junction(path: Path) -> bool:
    is_junc = getattr(path, "is_junction", None)
    return path.is_symlink() or (callable(is_junc) and bool(is_junc()))


def atomic_create_bytes(path: Path, data: bytes) -> None:
    """Create a new file exclusively without overwriting existing files or symlinks."""
    if path.exists() or _is_link_or_junction(path):
        raise FileExistsError(f"Target file already exists: {path}")

    tmp_path = _write_temp_bytes(path, data)
    try:
        try:
            os.link(tmp_path, path)
            return
        except FileExistsError:
            raise
        except OSError:
            # Some filesystems or sandboxes disallow hardlinks; fall back to O_CREAT|O_EXCL ('xb').
            if path.exists() or _is_link_or_junction(path):
                raise FileExistsError(f"Target file already exists: {path}")
            created_target = False
            try:
                with path.open("xb") as fh:
                    created_target = True
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
            except BaseException:
                if created_target:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def split_frontmatter_lines(lines: list[str]) -> tuple[list[str], list[str], bool]:
    """Split normalized lines into `(frontmatter_lines, body_lines, is_closed)`.

    Matches `metis.frontmatter.parse_frontmatter` semantics while preserving exact
    line boundaries for lossless edits.
    """
    if not lines or lines[0].lstrip("\ufeff").strip() != "---":
        return [], list(lines), True

    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            return list(lines[: idx + 1]), list(lines[idx + 1 :]), True

    return list(lines), [], False


def fence_indent_mask(lines: list[str]) -> list[int]:
    """Return per-line opening indentation for fenced code blocks, or `-1` if unfenced.

    Tracks each fenced block independently so adjacent unindented and indented
    code fences never bleed into each other.
    """
    indents = [-1] * len(lines)
    in_fence = False
    fence_char = ""
    fence_len = 0
    open_indent = -1

    for idx, line in enumerate(lines):
        if not in_fence:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                marker = match.group(1)
                info = match.group(2)
                if marker[0] == "`" and "`" in info:
                    continue
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                open_indent = len(line) - len(line.lstrip(" \t"))
                indents[idx] = open_indent
        else:
            indents[idx] = open_indent
            stripped = line.strip()
            if (
                stripped
                and len(stripped) >= fence_len
                and set(stripped) == {fence_char}
            ):
                in_fence = False
                fence_char = ""
                fence_len = 0
                open_indent = -1

    return indents


def fence_line_mask(lines: list[str]) -> list[bool]:
    """Return a boolean mask marking lines belonging to fenced code blocks."""
    return [indent >= 0 for indent in fence_indent_mask(lines)]
