"""Lossless verbatim vault compaction (`metis compact`).

Design invariants:
- Pure Python 3.11+ standard library only; cross-platform UTF-8 (`newline="\n"`).
- Config-driven paths & thresholds via `[compact]` in `config.toml`.
- Fail-closed privacy & hidden-path boundary: skips any private/hidden mind or
  stream file and refuses to write if `compact_archive_dir` resolves private,
  hidden, or outside the vault.
- Lossless & crash-safe: never summarizes or drops archived entries; always writes
  archive files atomically FIRST (`os.replace`), verifies, and ONLY THEN rewrites
  trimmed mind files or unlinks moved stream logs.
- Idempotent: tags archived mind entries with batch-safe fingerprints
  `<!-- metis-entry:<12-hex> -->` (preserving duplicate identical entries while
  staying idempotent on crash recovery) and archives stream collisions as verbatim
  `<!-- metis-stream-chunk:<12-hex> -->` chunks.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from metis._io import (
    atomic_write_bytes,
    atomic_write_text,
    fence_indent_mask,
    rel_posix,
    split_frontmatter_lines,
)
from metis.config import VaultConfig
from metis.handoff import extract_handoff_decisions, parse_handoff_cards
from metis.localtime import to_local
from metis.privacy import PrivacyGuard

_H2_RE = re.compile(r"^##\s+")
_TOP_BULLET_RE = re.compile(r"^(?:-|\*)\s+")
_ENTRY_MARKER_RE = re.compile(r"<!--\s*metis-entry:([0-9a-f]{12}(?:#\d+)?)\s*-->")
_DECISION_MARKER_RE = re.compile(r"<!--\s*metis-decision:([0-9a-f]{12})\s*-->")
_STREAM_CHUNK_MARKER_RE = re.compile(r"<!--\s*metis-stream-chunk:([0-9a-f]{12})\s*-->")
_STREAM_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?=$|[-_. ])")
_ENTRY_FULL_DATE_RE = re.compile(
    r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)"
    r"(?:(\s+|[Tt])(\d{1,2}):(\d{2})(?:(?::(\d{2}))(?!\d)|(?!:\d|\d))"
    r"(?:\s*([Zz]|[+-]\d{2}:?\d{2})(?!\d))?)?"
)
_ENTRY_YEAR_MONTH_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})(?!\d|-\d)")
_ENTRY_META_DATE_RE = re.compile(
    r"""^\s*(?:[-*]\s+)?(?:\*\*)?date(?::\*\*|\*\*:|:)\s*(["']?)"""
    r"""(\d{4})-(\d{2})"""
    r"""(?:(?:-(\d{2})(?!\d)(?:(\s+|[Tt])(\d{1,2}):(\d{2})(?:(?::(\d{2}))(?!\d)|(?!:\d|\d))(?:\s*([Zz]|[+-]\d{2}:?\d{2})(?!\d))?)?)|(?!\d|-\d))"""
    r"""\1""",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MindCompactResult:
    """Per-file compaction result for a core `mind/` file."""

    file: str
    archive_file: str
    total_entries: int
    archived_entries: int
    kept_entries: int
    already_archived: int
    changed: bool
    promoted_decisions: int = 0
    current_chars: int = 0
    kept_chars: int = 0
    max_entries: int = 0
    max_chars: int = 0
    archive_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "archive_file": self.archive_file,
            "archive_files": list(self.archive_files),
            "total_entries": self.total_entries,
            "archived_entries": self.archived_entries,
            "kept_entries": self.kept_entries,
            "already_archived": self.already_archived,
            "changed": self.changed,
            "promoted_decisions": self.promoted_decisions,
            "current_chars": self.current_chars,
            "kept_chars": self.kept_chars,
            "max_entries": self.max_entries,
            "max_chars": self.max_chars,
        }


@dataclass(frozen=True)
class CompactReport:
    """Structured result of running `compact_vault`."""

    vault_root: str
    dry_run: bool
    archive_dir: str
    mind_results: tuple[MindCompactResult, ...] = ()
    moved_files: tuple[str, ...] = ()
    kept_files: tuple[str, ...] = ()

    @property
    def total_archived_entries(self) -> int:
        return sum(item.archived_entries for item in self.mind_results)

    @property
    def total_moved_streams(self) -> int:
        return len(self.moved_files)

    @property
    def total_promoted_decisions(self) -> int:
        return sum(item.promoted_decisions for item in self.mind_results)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vault_root": self.vault_root,
            "dry_run": self.dry_run,
            "archive_dir": self.archive_dir,
            "mind_results": [item.to_dict() for item in self.mind_results],
            "moved_files": list(self.moved_files),
            "kept_files": list(self.kept_files),
            "total_archived_entries": self.total_archived_entries,
            "total_moved_streams": self.total_moved_streams,
            "total_promoted_decisions": self.total_promoted_decisions,
        }


@dataclass(frozen=True)
class _ParsedMindDoc:
    fm_lines: list[str]
    body_lines: list[str]
    entries: list[str]
    spans: list[tuple[int, int]]  # (start_idx, end_idx_exclusive) in body_lines
    mode: str  # "h2" or "bullet"


def _parse_mind_document(text: str) -> _ParsedMindDoc:
    """Losslessly split a mind Markdown document into discrete entries and exact spans."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]

    fm_lines, body_lines, fm_closed = split_frontmatter_lines(lines)
    if not fm_closed:
        return _ParsedMindDoc(
            fm_lines=lines,
            body_lines=[],
            entries=[],
            spans=[],
            mode="bullet",
        )

    fence_indents = fence_indent_mask(body_lines)
    h2_indices = [
        idx
        for idx, line in enumerate(body_lines)
        if fence_indents[idx] < 0 and _H2_RE.match(line)
    ]

    if h2_indices:
        entries: list[str] = []
        spans: list[tuple[int, int]] = []
        for pos, start in enumerate(h2_indices):
            end = h2_indices[pos + 1] if pos + 1 < len(h2_indices) else len(body_lines)
            trimmed_end = end
            while trimmed_end > start and not body_lines[trimmed_end - 1].strip():
                trimmed_end -= 1
            entries.append("\n".join(body_lines[start:trimmed_end]))
            spans.append((start, trimmed_end))
        return _ParsedMindDoc(
            fm_lines=fm_lines,
            body_lines=body_lines,
            entries=entries,
            spans=spans,
            mode="h2",
        )

    # Bullet mode: find each top-level bullet's exact line span without swallowing
    # unindented headings (e.g. `### ...`), unindented prose, or unindented code fences.
    entries = []
    spans = []
    idx = 0
    n_lines = len(body_lines)

    while idx < n_lines:
        line = body_lines[idx]
        if fence_indents[idx] < 0 and _TOP_BULLET_RE.match(line):
            start = idx
            idx += 1
            while idx < n_lines:
                nxt = body_lines[idx]
                if fence_indents[idx] >= 0:
                    # Only include fenced blocks opened with indentation belonging to this bullet.
                    if fence_indents[idx] > 0:
                        idx += 1
                        continue
                    break
                if _TOP_BULLET_RE.match(nxt):
                    break
                if not nxt.strip():
                    # Include blank lines inside bullet only if bridged to an indented continuation.
                    look = idx + 1
                    while look < n_lines and not body_lines[look].strip():
                        look += 1
                    if look < n_lines and (
                        (fence_indents[look] > 0)
                        or (
                            fence_indents[look] < 0
                            and bool(body_lines[look])
                            and body_lines[look][0].isspace()
                            and not _TOP_BULLET_RE.match(body_lines[look])
                        )
                    ):
                        idx += 1
                        continue
                    break
                if nxt[0].isspace():
                    idx += 1
                    continue
                # Unindented heading, prose, or delimiter ends the bullet cleanly.
                break

            trimmed_end = idx
            while trimmed_end > start and not body_lines[trimmed_end - 1].strip():
                trimmed_end -= 1
            entries.append("\n".join(body_lines[start:trimmed_end]))
            spans.append((start, trimmed_end))
        else:
            idx += 1

    return _ParsedMindDoc(
        fm_lines=fm_lines,
        body_lines=body_lines,
        entries=entries,
        spans=spans,
        mode="bullet",
    )


def _render_mind_document(parsed: _ParsedMindDoc, archive_indices: set[int]) -> str:
    """Remove only the exact line spans of entries whose index is in `archive_indices`."""
    removed_indices: set[int] = set()
    for idx, (start, end) in enumerate(parsed.spans):
        if idx in archive_indices:
            removed_indices.update(range(start, end))

    remaining_body: list[str] = []
    for idx, line in enumerate(parsed.body_lines):
        if idx in removed_indices:
            continue
        remaining_body.append(line)

    # Collapse runs of 2+ consecutive blank lines left by removed spans into 1 blank line.
    cleaned_body: list[str] = []
    blank_run = 0
    for line in remaining_body:
        if not line.strip():
            blank_run += 1
            if blank_run <= 1:
                cleaned_body.append("")
        else:
            blank_run = 0
            cleaned_body.append(line)

    while cleaned_body and not cleaned_body[-1].strip():
        cleaned_body.pop()
    if not parsed.fm_lines:
        while cleaned_body and not cleaned_body[0].strip():
            cleaned_body.pop(0)

    all_lines = [*parsed.fm_lines, *cleaned_body]
    rendered = "\n".join(all_lines)
    if rendered and not rendered.endswith("\n"):
        rendered += "\n"
    return rendered


def _entry_fingerprint(entry: str, occurrence: int = 1) -> str:
    """Deterministic occurrence-aware content fingerprint.

    Preserves duplicate identical entries within the same compaction batch
    (`fp`, `fp#2`, `fp#3`, ...) while remaining idempotent on crash recovery.
    """
    base = hashlib.sha256(entry.encode("utf-8")).hexdigest()[:12]
    return base if occurrence <= 1 else f"{base}#{occurrence}"


def _decision_fingerprint(tag: str, text: str) -> str:
    norm_tag = " ".join(tag.strip().split()).lower()
    norm_text = " ".join(text.strip().split()).lower()
    return hashlib.sha256(f"{norm_tag}|{norm_text}".encode("utf-8")).hexdigest()[:12]


def _promote_handoff_decisions(
    config: VaultConfig,
    guard: PrivacyGuard,
    overflow_entries: list[str],
    *,
    dry_run: bool,
    today: date,
) -> int:
    """Copy unique `**Decision:**` / `**Decision (...):**` lines from archived handoff cards into `mind/decisions.md`."""
    candidates: list[tuple[str, str, str, str]] = []
    for entry in overflow_entries:
        cards = parse_handoff_cards(entry)
        card_date = cards[0].timestamp.split(" ", 1)[0] if cards else today.isoformat()
        sess_id = cards[0].session_id if cards else ""
        for tag, dec_text in extract_handoff_decisions(entry):
            candidates.append((card_date, sess_id, tag, dec_text))

    if not candidates:
        return 0

    decisions_path = config.decisions_file
    if guard.is_private_path(decisions_path) or guard.is_hidden_path(decisions_path):
        return 0
    if decisions_path.exists() or decisions_path.is_symlink():
        if decisions_path.is_dir() or guard.is_private_file(decisions_path):
            return 0
        existing_text = (
            decisions_path.read_text(encoding="utf-8-sig")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )
    else:
        existing_text = ""

    existing_fps = set(_DECISION_MARKER_RE.findall(existing_text))
    existing_norm_texts = {
        " ".join(t.strip().split()).lower()
        for _, t in extract_handoff_decisions(existing_text)
    }
    # Normalize existing non-fenced bullet/prose statements without doing raw substring matching.
    existing_lines = existing_text.splitlines()
    existing_fences = fence_indent_mask(existing_lines)
    for idx, raw_line in enumerate(existing_lines):
        if existing_fences[idx] >= 0:
            continue
        cleaned_line = re.sub(r"<!--.*?-->", "", raw_line).strip()
        if not cleaned_line or cleaned_line.startswith("#"):
            continue
        cleaned_line = re.sub(r"^(?:[-*]\s+)", "", cleaned_line)
        cleaned_line = re.sub(r"^\[[^\]]+\]\s*", "", cleaned_line)
        cleaned_line = re.sub(r"\s+_\(from handoff[^)]*\)_\s*$", "", cleaned_line, flags=re.IGNORECASE)
        norm_stmt = " ".join(cleaned_line.strip().split()).lower()
        if norm_stmt:
            existing_norm_texts.add(norm_stmt)

    new_lines: list[str] = []
    for card_date, sess_id, tag, dec_text in candidates:
        fp = _decision_fingerprint(tag, dec_text)
        norm_text = " ".join(dec_text.strip().split()).lower()
        if fp in existing_fps or norm_text in existing_norm_texts:
            continue
        existing_fps.add(fp)
        existing_norm_texts.add(norm_text)
        prefix = f"**Decision ({tag}):**" if tag else "**Decision:**"
        origin = f" _(from handoff {sess_id})_" if sess_id else " _(from handoff)_"
        new_lines.append(f"- [{card_date}] {prefix} {dec_text}{origin} <!-- metis-decision:{fp} -->")

    if new_lines and not dry_run:
        if existing_text.strip():
            updated = existing_text.rstrip("\n") + "\n" + "\n".join(new_lines) + "\n"
        else:
            updated = "# Decisions\n\n" + "\n".join(new_lines) + "\n"
        atomic_write_text(decisions_path, updated)

    return len(new_lines)


def _build_utc_timestamp(
    year: int,
    month: int,
    day: int,
    sep: str | None,
    hour_str: str | None,
    minute_str: str | None,
    second_str: str | None,
    tz_str: str | None,
) -> tuple[int, int, int, int, int, int]:
    """Validate optional HH:MM[:SS] + ISO timezone offset and normalize to a UTC tuple."""
    if hour_str is None or minute_str is None:
        return (year, month, day, 0, 0, 0)
    hour = int(hour_str)
    minute = int(minute_str)
    second = int(second_str) if second_str is not None else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return (year, month, day, 0, 0, 0)

    if tz_str:
        tz_clean = tz_str.strip()
        if tz_clean.upper() == "Z":
            return (year, month, day, hour, minute, second)
        # Apply explicit ISO offsets without misinterpreting space-separated time ranges like `09:00-10:00`.
        apply_offset = (
            tz_clean.startswith("+")
            or (sep is not None and sep.upper() == "T")
            or second_str is not None
        )
        if apply_offset and len(tz_clean) in (5, 6) and tz_clean[0] in ("+", "-"):
            digits = tz_clean[1:].replace(":", "")
            if len(digits) == 4 and digits.isdigit():
                tz_h, tz_m = int(digits[:2]), int(digits[2:])
                if 0 <= tz_h <= 23 and 0 <= tz_m <= 59:
                    sign = 1 if tz_clean[0] == "+" else -1
                    offset = timezone(timedelta(hours=sign * tz_h, minutes=sign * tz_m))
                    utc_dt = datetime(
                        year, month, day, hour, minute, second, tzinfo=offset
                    ).astimezone(timezone.utc)
                    return (
                        utc_dt.year,
                        utc_dt.month,
                        utc_dt.day,
                        utc_dt.hour,
                        utc_dt.minute,
                        utc_dt.second,
                    )

    return (year, month, day, hour, minute, second)


def _extract_entry_timestamp(entry: str) -> tuple[int, int, int, int, int, int] | None:
    """Extract UTC `(year, month, day, hour, minute, second)` from a dated entry, or `None`."""
    normalized = entry.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    first_line = lines[0] if lines else ""

    for match in _ENTRY_FULL_DATE_RE.finditer(first_line):
        y, mo, d = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if 1900 <= y <= 2100:
            try:
                date(y, mo, d)
            except ValueError:
                continue
            return _build_utc_timestamp(
                y,
                mo,
                d,
                match.group(4),
                match.group(5),
                match.group(6),
                match.group(7),
                match.group(8),
            )

    header_ym: tuple[int, int, int, int, int, int] | None = None
    for match in _ENTRY_YEAR_MONTH_RE.finditer(first_line):
        y, mo = int(match.group(1)), int(match.group(2))
        if 1900 <= y <= 2100 and 1 <= mo <= 12:
            header_ym = (y, mo, 0, 0, 0, 0)
            break

    meta_ym: tuple[int, int, int, int, int, int] | None = None
    fence_indents = fence_indent_mask(lines)
    for idx, line in enumerate(lines):
        if idx == 0 or fence_indents[idx] >= 0:
            continue
        match = _ENTRY_META_DATE_RE.match(line)
        if not match:
            continue
        y, mo = int(match.group(2)), int(match.group(3))
        if not (1900 <= y <= 2100):
            continue
        if match.group(4) is not None:
            d = int(match.group(4))
            try:
                date(y, mo, d)
            except ValueError:
                continue
            return _build_utc_timestamp(
                y,
                mo,
                d,
                match.group(5),
                match.group(6),
                match.group(7),
                match.group(8),
                match.group(9),
            )
        if 1 <= mo <= 12 and meta_ym is None:
            meta_ym = (y, mo, 0, 0, 0, 0)

    return header_ym or meta_ym


def _extract_entry_month(entry: str, fallback_today: date) -> str:
    """Extract `YYYY-MM` from an entry's header or metadata `date:` line, else `fallback_today`."""
    ts = _extract_entry_timestamp(entry)
    if ts is not None:
        return f"{ts[0]:04d}-{ts[1]:02d}"
    return fallback_today.strftime("%Y-%m")


def _order_entry_indices_oldest_first(entries: Sequence[str]) -> list[int]:
    """Return entry indices sorted oldest-first; undated entries stay after dated entries in original order."""

    def _sort_key(idx: int) -> tuple[int, tuple[int, int, int, int, int, int], int]:
        ts = _extract_entry_timestamp(entries[idx])
        if ts is not None:
            return (0, ts, idx)
        return (1, (0, 0, 0, 0, 0, 0), idx)

    return sorted(range(len(entries)), key=_sort_key)


def _validate_archive_target_file(
    guard: PrivacyGuard,
    archive_file: Path,
    root: Path,
) -> str:
    """Validate a monthly archive target path fail-closed before calling `rel_posix`."""
    if archive_file.is_symlink():
        raise ValueError(f"Compaction archive file cannot be a symlink: {archive_file.name}")
    if (
        guard.is_private_path(archive_file)
        or guard.is_hidden_path(archive_file)
        or not guard.is_within_vault(archive_file)
    ):
        raise ValueError(
            f"Compaction archive path resolves inside a private, hidden, or external path: {archive_file.name}"
        )
    archive_rel = rel_posix(archive_file, root)
    if archive_file.exists():
        if archive_file.is_dir() or guard.is_private_file(archive_file):
            raise ValueError(f"Compaction archive file is private or invalid: {archive_rel}")
    return archive_rel


def _compute_overflow_count(
    parsed: _ParsedMindDoc,
    ordered_oldest_first: Sequence[int],
    current_chars: int,
    max_entries: int,
    max_chars: int,
) -> int:
    """Return how many oldest entries `metis compact` would archive under the given caps."""
    total = len(parsed.entries)
    overflow_count = max(0, total - max_entries)
    if max_chars > 0 and total > 1:
        while overflow_count < total - 1:
            if overflow_count == 0:
                candidate_chars = current_chars
            else:
                candidate_chars = len(
                    _render_mind_document(parsed, set(ordered_oldest_first[:overflow_count]))
                )
            if candidate_chars <= max_chars:
                break
            overflow_count += 1
    return overflow_count


def _mind_compact_specs(config: VaultConfig) -> tuple[tuple[Path, int, int, bool], ...]:
    """Core `mind/` files with their `[compact]` entry/char caps and decision-promotion flag."""
    return (
        (
            config.handoff_file,
            config.compact.handoff_max_entries,
            config.compact.handoff_max_chars,
            True,
        ),
        (
            config.state_file,
            config.compact.state_max_entries,
            config.compact.state_max_chars,
            False,
        ),
        (
            config.memory_file,
            config.compact.memory_max_entries,
            config.compact.memory_max_chars,
            False,
        ),
        (
            config.decisions_file,
            config.compact.decisions_max_entries,
            config.compact.decisions_max_chars,
            False,
        ),
    )


def detect_compact_overflows(
    config: VaultConfig,
    guard: PrivacyGuard | None = None,
) -> tuple[str, ...]:
    """Strictly read-only check: vault-relative `mind/` files exceeding `[compact]` caps.

    Uses the exact same parsing and overflow rules as `metis compact` / `metis doctor`
    but performs zero disk writes and skips private, hidden, or unreadable files.
    """
    guard = guard if guard is not None else PrivacyGuard(config)
    root = config.vault_root.resolve()
    overflowing: list[str] = []
    for file_path, max_entries, max_chars, _ in _mind_compact_specs(config):
        try:
            if guard.is_private_path(file_path) or guard.is_hidden_path(file_path):
                continue
            if not file_path.is_file() or guard.is_private_file(file_path):
                continue
            raw_text = file_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
        parsed = _parse_mind_document(normalized)
        if not parsed.entries:
            continue
        ordered = _order_entry_indices_oldest_first(parsed.entries)
        if _compute_overflow_count(parsed, ordered, len(normalized), max_entries, max_chars) > 0:
            overflowing.append(rel_posix(file_path, root))
    return tuple(overflowing)


def _compact_single_mind_file(
    config: VaultConfig,
    guard: PrivacyGuard,
    source_file: Path,
    max_entries: int,
    max_chars: int = 0,
    *,
    dry_run: bool,
    promote_decisions: bool = False,
    today: date | None = None,
) -> MindCompactResult | None:
    if guard.is_private_path(source_file) or guard.is_hidden_path(source_file):
        return None
    if not (source_file.exists() or source_file.is_symlink()):
        return None
    if source_file.is_dir() or guard.is_private_file(source_file):
        return None

    root = config.vault_root.resolve()
    source_rel = rel_posix(source_file, root)
    archive_dir = config.compact_archive_dir
    if guard.is_private_path(archive_dir) or guard.is_hidden_path(archive_dir):
        raise ValueError(
            f"Compaction archive path resolves inside a private or hidden path: {rel_posix(archive_dir, root)}"
        )

    effective_today = today if today is not None else datetime.now(timezone.utc).date()
    fallback_month = effective_today.strftime("%Y-%m")

    raw_text = source_file.read_text(encoding="utf-8-sig")
    raw_normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    current_chars = len(raw_normalized)
    parsed = _parse_mind_document(raw_normalized)
    total = len(parsed.entries)

    ordered_oldest_first = _order_entry_indices_oldest_first(parsed.entries)
    overflow_count = _compute_overflow_count(
        parsed,
        ordered_oldest_first,
        current_chars,
        max_entries,
        max_chars,
    )

    if overflow_count == 0:
        default_archive_file = archive_dir / f"{source_file.stem}-{fallback_month}.md"
        default_archive_rel = _validate_archive_target_file(guard, default_archive_file, root)
        return MindCompactResult(
            file=source_rel,
            archive_file=default_archive_rel,
            archive_files=(),
            total_entries=total,
            archived_entries=0,
            kept_entries=total,
            already_archived=0,
            changed=False,
            current_chars=current_chars,
            kept_chars=current_chars,
            max_entries=max_entries,
            max_chars=max_chars,
        )

    overflow_indices = ordered_oldest_first[:overflow_count]
    archive_index_set = set(overflow_indices)
    overflow = [parsed.entries[i] for i in overflow_indices]
    kept_count = total - overflow_count
    updated_main = _render_mind_document(parsed, archive_index_set)
    kept_chars = len(updated_main)

    buckets: dict[str, list[str]] = {}
    for entry in overflow:
        month_str = _extract_entry_month(entry, effective_today)
        buckets.setdefault(month_str, []).append(entry)

    targeted_archive_rels: list[str] = []
    pending_writes: list[tuple[Path, str, list[str]]] = []
    total_new_blocks = 0
    already_archived = 0

    for month_str in sorted(buckets.keys()):
        month_archive_file = archive_dir / f"{source_file.stem}-{month_str}.md"
        month_archive_rel = _validate_archive_target_file(guard, month_archive_file, root)

        targeted_archive_rels.append(month_archive_rel)

        existing_archive_text = ""
        if month_archive_file.exists():
            existing_archive_text = (
                month_archive_file.read_text(encoding="utf-8-sig")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
            )

        existing_markers = set(_ENTRY_MARKER_RE.findall(existing_archive_text))
        new_blocks: list[str] = []
        new_fingerprints: list[str] = []
        batch_counts: dict[str, int] = {}

        for entry in buckets[month_str]:
            occ = batch_counts.get(entry, 0) + 1
            batch_counts[entry] = occ
            fp = _entry_fingerprint(entry, occ)
            if fp in existing_markers:
                already_archived += 1
                continue
            existing_markers.add(fp)
            new_fingerprints.append(fp)
            new_blocks.append(f"<!-- metis-entry:{fp} -->\n{entry}")

        if new_blocks:
            total_new_blocks += len(new_blocks)
            if existing_archive_text.strip():
                updated_archive = (
                    existing_archive_text.rstrip("\n")
                    + "\n\n"
                    + "\n\n".join(new_blocks)
                    + "\n"
                )
            else:
                updated_archive = (
                    f"# Archive — {source_rel} ({month_str})\n\n"
                    + "\n\n".join(new_blocks)
                    + "\n"
                )
            pending_writes.append((month_archive_file, updated_archive, new_fingerprints))

    promoted_decisions = 0
    if promote_decisions and overflow and dry_run:
        promoted_decisions = _promote_handoff_decisions(
            config,
            guard,
            overflow,
            dry_run=True,
            today=effective_today,
        )

    if not dry_run:
        # Step 1 (crash-safe): write and verify ALL targeted monthly archive files FIRST.
        for month_archive_file, updated_archive, new_fingerprints in pending_writes:
            atomic_write_text(month_archive_file, updated_archive)
            verified_text = month_archive_file.read_text(encoding="utf-8")
            verified_markers = set(_ENTRY_MARKER_RE.findall(verified_text))
            missing = [fp for fp in new_fingerprints if fp not in verified_markers]
            if missing:
                raise OSError(f"Failed to verify archived entries in {month_archive_file}: {missing}")

        # Step 1b: promote unique decisions from archived handoff cards before trimming handoff.md.
        if promote_decisions and overflow:
            promoted_decisions = _promote_handoff_decisions(
                config,
                guard,
                overflow,
                dry_run=False,
                today=effective_today,
            )

        # Step 2: only after archive (and decision promotion) succeeds, rewrite trimmed main file atomically.
        atomic_write_text(source_file, updated_main)

    archive_files_tuple = tuple(sorted(targeted_archive_rels))
    return MindCompactResult(
        file=source_rel,
        archive_file=archive_files_tuple[-1],
        archive_files=archive_files_tuple,
        total_entries=total,
        archived_entries=total_new_blocks,
        kept_entries=kept_count,
        already_archived=already_archived,
        changed=True,
        promoted_decisions=promoted_decisions,
        current_chars=current_chars,
        kept_chars=kept_chars,
        max_entries=max_entries,
        max_chars=max_chars,
    )


def _extract_stream_file_date(filename: str) -> date | None:
    match = _STREAM_DATE_RE.match(filename)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _compact_stream_files(
    config: VaultConfig,
    guard: PrivacyGuard,
    *,
    dry_run: bool,
    today: date,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    stream_dir = config.stream_dir
    if (
        not stream_dir.is_dir()
        or guard.is_private_path(stream_dir)
        or guard.is_hidden_path(stream_dir)
    ):
        return (), ()

    root = config.vault_root.resolve()
    stream_dir_resolved = stream_dir.resolve()
    compact_archive_resolved = config.compact_archive_dir.resolve()
    cutoff = today - timedelta(days=config.compact.stream_keep_days)
    # Preserve full relative `paths.stream` path under compact_archive_dir (no flattening).
    stream_rel_dir = Path(rel_posix(stream_dir_resolved, root))
    dest_base = config.compact_archive_dir / stream_rel_dir

    moved: list[str] = []
    kept: list[str] = []

    for stream_file in guard.iter_public_markdown(stream_dir):
        try:
            stream_file_resolved = stream_file.resolve()
        except OSError:
            continue
        if stream_file_resolved.is_relative_to(compact_archive_resolved):
            continue
        rel_src = rel_posix(stream_file, root)
        file_date = _extract_stream_file_date(stream_file.name)
        if file_date is None or file_date >= cutoff:
            kept.append(rel_src)
            continue

        # Safely skip symlinks pointing outside `stream_dir`.
        try:
            rel_to_stream = stream_file.resolve().relative_to(stream_dir_resolved)
        except ValueError:
            kept.append(rel_src)
            continue

        dest_file = dest_base / rel_to_stream

        if (
            guard.is_private_path(dest_file)
            or guard.is_hidden_path(dest_file)
            or not guard.is_within_vault(dest_file)
        ):
            raise ValueError(f"Stream archive destination violates vault safety: {dest_file}")
        if dest_file.exists() or dest_file.is_symlink():
            if dest_file.is_dir() or guard.is_private_file(dest_file):
                raise ValueError(f"Stream archive destination is private or invalid: {dest_file}")

        if not dry_run:
            src_bytes = stream_file.read_bytes()
            src_sha256 = hashlib.sha256(src_bytes).hexdigest()

            if not dest_file.exists():
                atomic_write_bytes(dest_file, src_bytes)
                dest_sha256 = hashlib.sha256(dest_file.read_bytes()).hexdigest()
                if dest_sha256 != src_sha256:
                    raise OSError(f"SHA-256 verification failed for archived stream {dest_file}.")
                stream_file.unlink()
            else:
                dest_bytes = dest_file.read_bytes()
                dest_sha256 = hashlib.sha256(dest_bytes).hexdigest()
                if dest_sha256 == src_sha256:
                    stream_file.unlink()
                else:
                    dest_text = (
                        dest_file.read_text(encoding="utf-8")
                        .replace("\r\n", "\n")
                        .replace("\r", "\n")
                    )
                    src_text = (
                        stream_file.read_text(encoding="utf-8")
                        .replace("\r\n", "\n")
                        .replace("\r", "\n")
                    )
                    dest_stripped = dest_text.rstrip("\n")
                    src_stripped = src_text.rstrip("\n")
                    if dest_stripped and src_stripped.startswith(dest_stripped):
                        # Append-only prefix continuation: preserve exact verbatim suffix.
                        tail = src_stripped[len(dest_stripped) :]
                        if tail.strip():
                            merged = f"{dest_stripped}{tail}\n"
                            atomic_write_text(dest_file, merged)
                            if tail.strip() not in dest_file.read_text(encoding="utf-8"):
                                raise OSError(
                                    f"Failed to verify appended stream suffix in {dest_file}."
                                )
                    else:
                        chunk_fp = hashlib.sha256(src_text.encode("utf-8")).hexdigest()[:12]
                        existing_chunks = set(_STREAM_CHUNK_MARKER_RE.findall(dest_text))
                        if chunk_fp not in existing_chunks and src_stripped not in dest_text:
                            chunk_marker = f"<!-- metis-stream-chunk:{chunk_fp} -->"
                            merged = (
                                f"{dest_stripped}\n\n{chunk_marker}\n{src_stripped}\n"
                                if dest_stripped
                                else f"{chunk_marker}\n{src_stripped}\n"
                            )
                            atomic_write_text(dest_file, merged)
                            if chunk_marker not in dest_file.read_text(encoding="utf-8"):
                                raise OSError(
                                    f"Failed to verify verbatim stream chunk in {dest_file}."
                                )
                    stream_file.unlink()

        moved.append(rel_src)

    return tuple(moved), tuple(kept)


def compact_vault(
    config: VaultConfig,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> CompactReport:
    """Losslessly compact overflowing `mind/` files and archive old `stream/` logs."""
    guard = PrivacyGuard(config)
    archive_dir = config.compact_archive_dir
    if (
        guard.is_private_path(archive_dir)
        or guard.is_hidden_path(archive_dir)
        or not guard.is_within_vault(archive_dir)
    ):
        raise ValueError(
            "Configured compact archive directory resolves private, hidden, or outside vault."
        )
    if (archive_dir.exists() or archive_dir.is_symlink()) and (
        archive_dir.is_symlink() or not archive_dir.is_dir()
    ):
        raise ValueError(
            "Configured compact archive directory must be a real directory, not a file or symlink."
        )

    root = config.vault_root.resolve()
    if now is None:
        today = datetime.now(timezone.utc).date()
    elif now.tzinfo is not None:
        today = now.astimezone(timezone.utc).date()
    else:
        today = now.replace(tzinfo=timezone.utc).date()

    mind_specs = _mind_compact_specs(config)

    mind_results: list[MindCompactResult] = []
    for file_path, max_entries, max_chars, promote_dec in mind_specs:
        res = _compact_single_mind_file(
            config,
            guard,
            file_path,
            max_entries,
            max_chars=max_chars,
            dry_run=dry_run,
            promote_decisions=promote_dec,
            today=today,
        )
        if res is not None:
            mind_results.append(res)

    moved_files, kept_files = _compact_stream_files(
        config,
        guard,
        dry_run=dry_run,
        # Daily stream files are named by local date, so their age is measured in local days.
        today=to_local(config, now).date(),
    )

    return CompactReport(
        vault_root=str(root),
        dry_run=dry_run,
        archive_dir=rel_posix(archive_dir, root),
        mind_results=tuple(mind_results),
        moved_files=moved_files,
        kept_files=kept_files,
    )


def format_compact_report(report: CompactReport) -> str:
    """Render a concise human-readable summary of a `CompactReport`."""
    prefix = "Metis Compact [DRY-RUN]" if report.dry_run else "Metis Compact"
    lines = [
        prefix,
        f"Vault: {report.vault_root}",
        f"Archive dir: {report.archive_dir}",
        "",
        f"Mind entries archived: {report.total_archived_entries}",
    ]
    for item in report.mind_results:
        state_label = "compact" if item.changed else "ok"
        promoted_suffix = (
            f", promoted_decisions={item.promoted_decisions}"
            if item.promoted_decisions
            else ""
        )
        cap_suffix = f" (cap={item.max_chars})" if item.max_chars > 0 else ""
        chars_suffix = (
            f", chars={item.current_chars}->{item.kept_chars}{cap_suffix}"
            if item.changed
            else f", chars={item.current_chars}{cap_suffix}"
        )
        lines.append(
            f"  - {item.file} [{state_label}]: "
            f"total={item.total_entries}, archived={item.archived_entries}, "
            f"already_archived={item.already_archived}, kept={item.kept_entries}"
            f"{promoted_suffix}{chars_suffix}"
        )

    lines.append(
        f"Stream files moved: {report.total_moved_streams} (kept: {len(report.kept_files)})"
    )
    for rel_path in report.moved_files:
        lines.append(f"  - moved: {rel_path}")
    return "\n".join(lines)
