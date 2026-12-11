"""Strictly read-only memory accuracy audit for Metis vaults (`metis verify`).

Design invariants:
- Pure Python 3 standard library only; cross-platform UTF-8 safety.
- Strictly read-only: NEVER creates, modifies, touches, or deletes any file,
  directory, or database.
- Config-driven paths & thresholds: resolves all `mind/` and `tasks/` paths and
  `[verify].stale_days` from `VaultConfig`.
- Fail-closed privacy boundary: strictly honors `PrivacyGuard`; notes inside
  `private/` (or `privacy.exclude_paths`), hidden dot-paths, and notes/tasks
  with `visibility: private` are never read, scanned, or leaked in output.

Checks performed:
1. Broken `[[wikilink]]` and missing file references across `mind/` files
   (`rules.md`, `handoff.md`, `state.md`, `decisions.md`, `memory.md`,
   `profile.md`) and public `tasks/` files (including `evidence_refs`).
2. Closed-task drift: public `tasks/` in `done` or `cancelled` status that are
   still referenced as active in `mind/state.md` or `mind/handoff.md`.
3. Stale memory records: `mind/handoff.md` or `mind/state.md` not updated
   within `stale_days` (configurable via `config.toml` `[verify].stale_days`,
   default 14 days).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from metis._io import _is_link_or_junction, fence_line_mask, rel_posix, split_frontmatter_lines
from metis.config import VaultConfig
from metis.frontmatter import parse_frontmatter
from metis.handoff import parse_handoff_cards
from metis.lint import (
    _EXTERNAL_SCHEME_RE,
    _HTML_COMMENT_RE,
    _MD_LINK_RE,
    _WIKILINK_RE,
    _iter_public_assets,
    _normalize_key,
    _parse_wikilink_target,
    _strip_code_preserving_lines,
)
from metis.privacy import PrivacyGuard
from metis.tasks import _build_task_id_word_pattern, list_tasks

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_CLOSED_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[[xX-]\]\s+")
_CLOSED_LINE_PREFIX_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:done|completed|finished|closed|cancelled|canceled|shipped|resolved)(?:\*\*)?\s*[:\-]",
    re.IGNORECASE,
)
_CLOSED_INLINE_MARKER_RE = re.compile(
    r"(?:"
    r"[\(\[]\s*(?:done|completed|finished|closed|cancelled|canceled|shipped|resolved)\s*[\)\]]"
    r"|\bstatus\s*[:=]\s*(?:done|cancelled|canceled)\b"
    r")",
    re.IGNORECASE,
)
_CLOSED_HEADING_WORDS = frozenset(
    {"done", "completed", "finished", "closed", "cancelled", "canceled", "archived", "history", "shipped"}
)
_ISO_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_HANDOFF_TS_FMT = "%Y-%m-%d %H:%M"


@dataclass(frozen=True)
class BrokenReference:
    """A broken `[[wikilink]]` or missing file reference found by `metis verify`."""

    source: str
    target: str
    raw: str
    line: int
    kind: str  # "wikilink", "markdown_link", "file_path", or "evidence_ref"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "raw": self.raw,
            "line": self.line,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class ClosedTaskDrift:
    """A `done`/`cancelled` public task still referenced as active in `state.md` or `handoff.md`."""

    task_id: str
    task_status: str
    task_title: str
    source: str
    line: int
    excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_status": self.task_status,
            "task_title": self.task_title,
            "source": self.source,
            "line": self.line,
            "excerpt": self.excerpt,
        }


@dataclass(frozen=True)
class StaleRecord:
    """A `mind/handoff.md` or `mind/state.md` file older than the configured staleness threshold."""

    path: str
    age_days: int
    threshold_days: int
    last_updated: str
    source_of_timestamp: str  # "handoff_card", "frontmatter", or "mtime"

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "age_days": self.age_days,
            "threshold_days": self.threshold_days,
            "last_updated": self.last_updated,
            "source_of_timestamp": self.source_of_timestamp,
        }


@dataclass(frozen=True)
class VerifyReport:
    """Structured read-only memory accuracy audit report."""

    vault_root: str
    scanned_files: int
    stale_days_threshold: int
    broken_references: tuple[BrokenReference, ...] = ()
    closed_task_drift: tuple[ClosedTaskDrift, ...] = ()
    stale_records: tuple[StaleRecord, ...] = ()

    @property
    def has_issues(self) -> bool:
        return bool(self.broken_references or self.closed_task_drift or self.stale_records)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": not self.has_issues,
            "vault_root": self.vault_root,
            "scanned_files": self.scanned_files,
            "stale_days_threshold": self.stale_days_threshold,
            "counts": {
                "broken_references": len(self.broken_references),
                "closed_task_drift": len(self.closed_task_drift),
                "stale_records": len(self.stale_records),
            },
            "broken_references": [item.to_dict() for item in self.broken_references],
            "closed_task_drift": [item.to_dict() for item in self.closed_task_drift],
            "stale_records": [item.to_dict() for item in self.stale_records],
        }


def _build_public_lookup(
    guard: PrivacyGuard,
    public_md_files: list[Path],
) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    root = guard.config.vault_root.resolve()
    md_rel_no_ext: set[str] = set()
    md_rel_with_ext: set[str] = set()
    md_stems: set[str] = set()

    for md_path in public_md_files:
        rel = rel_posix(md_path, root)
        rel_lower = _normalize_key(rel)
        md_rel_with_ext.add(rel_lower)
        if rel_lower.endswith(".md"):
            md_rel_no_ext.add(rel_lower[:-3])
        md_stems.add(md_path.stem.lower())

    asset_rels, asset_names = _iter_public_assets(guard)
    return md_rel_no_ext, md_rel_with_ext, md_stems, asset_rels, asset_names


def _is_private_target_ref(config: VaultConfig, guard: PrivacyGuard, target: str) -> bool:
    """Return True if a referenced path targets a private path or an existing `visibility: private` note."""
    cleaned = target.strip().replace("\\", "/").lstrip("./")
    if not cleaned:
        return False

    root = config.vault_root.resolve()
    # Check lexical private prefixes (catches references like `private/secret` or `private/secret.md`).
    priv_prefixes: list[str] = []
    for priv_path in config.private_paths:
        try:
            priv_rel = priv_path.resolve().relative_to(root).as_posix().strip("/").lower()
        except (OSError, ValueError):
            continue
        if priv_rel:
            priv_prefixes.append(priv_rel)

    cleaned_lower = cleaned.strip("/").lower()
    for prefix in priv_prefixes:
        if cleaned_lower == prefix or cleaned_lower.startswith(f"{prefix}/"):
            return True

    # Check if the candidate file exists inside the vault and is private by path or frontmatter.
    candidates = [cleaned]
    if not cleaned_lower.endswith(".md"):
        candidates.append(f"{cleaned}.md")

    for cand_rel in candidates:
        cand_path = root / cand_rel
        try:
            resolved = cand_path.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        if guard.is_private_path(cand_path):
            return True
        if (cand_path.exists() or cand_path.is_symlink()) and cand_path.is_file():
            if guard.is_private_file(cand_path):
                return True
    return False


def _is_existing_logical_ledger(config: VaultConfig, key: str) -> bool:
    """Treat `stream/checkpoints.jsonl` / `stream/learnings.jsonl` references as existing
    when only device shards (`<ledger>.<device>.jsonl`) hold the records."""
    root = config.vault_root.resolve()
    for base_file, ledger_files in (
        (config.checkpoints_file, config.checkpoint_ledger_files),
        (config.learnings_file, config.learning_ledger_files),
    ):
        try:
            base_key = _normalize_key(rel_posix(base_file, root))
        except (OSError, ValueError):
            continue
        if key == base_key and ledger_files:
            return True
    return False


def _target_exists_public(
    target: str,
    *,
    source_path: Path,
    config: VaultConfig,
    guard: PrivacyGuard,
    md_rel_no_ext: set[str],
    md_rel_with_ext: set[str],
    md_stems: set[str],
    asset_rels: set[str],
    asset_names: set[str],
    allow_stem: bool,
) -> bool:
    key = _normalize_key(target)
    if not key:
        return True
    if _is_existing_logical_ledger(config, key):
        return True
    key_no_md = key[:-3] if key.endswith(".md") else key

    if "/" in key:
        suffix_no_md = f"/{key_no_md}"
        suffix_with_ext = f"/{key}"
        if (
            key in md_rel_with_ext
            or key_no_md in md_rel_no_ext
            or (allow_stem and any(p.endswith(suffix_no_md) for p in md_rel_no_ext))
            or key in asset_rels
            or (allow_stem and any(a.endswith(suffix_with_ext) for a in asset_rels))
        ):
            return True
    else:
        if (
            key in md_rel_with_ext
            or key in asset_rels
            or (allow_stem and (key_no_md in md_stems or key in asset_names))
        ):
            return True

    # Also allow links relative to the source file's directory (standard Markdown links).
    root = config.vault_root.resolve()
    for base in (source_path.parent, root):
        for suffix in ("", ".md") if not key.endswith(".md") else ("",):
            cand = base / f"{target}{suffix}"
            try:
                resolved = cand.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                continue
            if resolved.is_file() and not guard.is_private_path(cand) and not guard.is_hidden_path(cand):
                if not resolved.name.lower().endswith(".md") or not guard.is_private_file(resolved):
                    return True
    return False


def _build_vault_folder_file_regex(config: VaultConfig) -> re.Pattern[str] | None:
    """Build a regex matching explicit vault-folder-prefixed `.md` / `.jsonl` paths."""
    raw_dirs = (
        config.paths.mind,
        config.paths.stream,
        config.paths.wiki,
        config.paths.tasks,
        config.paths.inbox,
        config.paths.projects,
        config.paths.areas,
        config.paths.archive,
    )
    root = config.vault_root.resolve()
    priv_prefixes = {
        priv.resolve().relative_to(root).as_posix().strip("/").lower()
        for priv in config.private_paths
        if priv.resolve() != root
    }

    prefixes: list[str] = []
    for d in raw_dirs:
        cleaned = d.strip().replace("\\", "/").strip("/")
        if not cleaned:
            continue
        low = cleaned.lower()
        if any(low == p or low.startswith(f"{p}/") for p in priv_prefixes):
            continue
        if cleaned not in prefixes:
            prefixes.append(cleaned)

    if not prefixes:
        return None
    alt = "|".join(re.escape(p) for p in sorted(prefixes, key=len, reverse=True))
    return re.compile(
        rf"(?<![A-Za-z0-9_./:-])(?:{alt})/[A-Za-z0-9._/\-]+\.(?:md|jsonl)(?=$|[^A-Za-z0-9._/\-])"
    )


def _strip_fences_and_comments_preserving_lines(text: str) -> str:
    """Strip fenced code blocks and HTML comments while keeping inline code and line numbers."""

    def _keep_newlines(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    no_comments = _HTML_COMMENT_RE.sub(_keep_newlines, text)
    lines = no_comments.split("\n")
    fenced = fence_line_mask(lines)
    return "\n".join("" if fenced[i] else ln for i, ln in enumerate(lines))


def _collect_verify_target_files(config: VaultConfig, guard: PrivacyGuard) -> list[Path]:
    """Collect public `mind/` core files and public `tasks/` Markdown files to inspect."""
    mind_candidates = (
        config.rules_file,
        config.handoff_file,
        config.state_file,
        config.decisions_file,
        config.memory_file,
        config.profile_file,
    )
    files: list[Path] = []
    seen: set[Path] = set()

    for path in mind_candidates:
        if not path.is_file() or _is_link_or_junction(path):
            continue
        if guard.is_private_file(path) or guard.is_hidden_path(path):
            continue
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            files.append(path)

    tasks_dir = config.tasks_dir
    if (
        tasks_dir.is_dir()
        and not _is_link_or_junction(tasks_dir)
        and not guard.is_private_path(tasks_dir)
        and not guard.is_hidden_path(tasks_dir)
    ):
        for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith(".") or entry.suffix.lower() != ".md":
                continue
            if _is_link_or_junction(entry) or not entry.is_file():
                continue
            if guard.is_private_file(entry) or guard.is_hidden_path(entry):
                continue
            resolved = entry.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(entry)

    return files


def _check_broken_references(
    config: VaultConfig,
    guard: PrivacyGuard,
    target_files: list[Path],
    public_md_files: list[Path],
) -> tuple[BrokenReference, ...]:
    root = config.vault_root.resolve()
    md_rel_no_ext, md_rel_with_ext, md_stems, asset_rels, asset_names = _build_public_lookup(
        guard, public_md_files
    )
    folder_file_re = _build_vault_folder_file_regex(config)
    tasks_dir_resolved = config.tasks_dir.resolve()

    broken: list[BrokenReference] = []

    for src_path in target_files:
        text = guard.read_public_text(src_path)
        if text is None:
            continue
        source_rel = rel_posix(src_path, root)
        normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")

        # Mask frontmatter lines for body scanning while keeping exact 1-based line numbers.
        all_lines = normalized.split("\n")
        fm_lines, _, fm_closed = split_frontmatter_lines(all_lines)
        body_masked_lines = list(all_lines)
        if fm_lines and fm_closed:
            for i in range(len(fm_lines)):
                body_masked_lines[i] = ""

        body_with_lines = "\n".join(body_masked_lines)
        no_code = _strip_code_preserving_lines(body_with_lines)
        no_fences = _strip_fences_and_comments_preserving_lines(body_with_lines)

        no_code_lines = no_code.split("\n")
        no_fences_lines = no_fences.split("\n")

        for line_no, (line_no_code, line_with_inline) in enumerate(
            zip(no_code_lines, no_fences_lines), start=1
        ):
            reported_on_line: set[str] = set()

            # 1. Wikilinks `[[target]]`
            for match in _WIKILINK_RE.finditer(line_no_code):
                target = _parse_wikilink_target(match.group(1))
                if not target:
                    continue
                if _is_private_target_ref(config, guard, target):
                    continue
                if not _target_exists_public(
                    target,
                    source_path=src_path,
                    config=config,
                    guard=guard,
                    md_rel_no_ext=md_rel_no_ext,
                    md_rel_with_ext=md_rel_with_ext,
                    md_stems=md_stems,
                    asset_rels=asset_rels,
                    asset_names=asset_names,
                    allow_stem=True,
                ):
                    norm_key = _normalize_key(target)
                    reported_on_line.add(norm_key)
                    if not norm_key.endswith(".md"):
                        reported_on_line.add(f"{norm_key}.md")
                    broken.append(
                        BrokenReference(
                            source=source_rel,
                            target=target,
                            raw=match.group(0),
                            line=line_no,
                            kind="wikilink",
                        )
                    )

            # 2. Relative Markdown links `[text](path)`
            for match in _MD_LINK_RE.finditer(line_no_code):
                href = match.group(1).strip()
                if not href or href.startswith("#") or _EXTERNAL_SCHEME_RE.match(href):
                    continue
                href = href.split()[0].split("#", 1)[0].split("?", 1)[0]
                href = unquote(href).replace("\\", "/")
                if href.startswith("./"):
                    href = href[2:]
                href = href.strip("/")
                if not href:
                    continue
                if _is_private_target_ref(config, guard, href):
                    continue
                if not _target_exists_public(
                    href,
                    source_path=src_path,
                    config=config,
                    guard=guard,
                    md_rel_no_ext=md_rel_no_ext,
                    md_rel_with_ext=md_rel_with_ext,
                    md_stems=md_stems,
                    asset_rels=asset_rels,
                    asset_names=asset_names,
                    allow_stem=False,
                ):
                    norm_key = _normalize_key(href)
                    if norm_key not in reported_on_line:
                        reported_on_line.add(norm_key)
                        broken.append(
                            BrokenReference(
                                source=source_rel,
                                target=href,
                                raw=match.group(0),
                                line=line_no,
                                kind="markdown_link",
                            )
                        )

            # 3. Explicit vault-folder-prefixed file references (`wiki/foo.md`, `tasks/T-9.md`, etc.)
            if folder_file_re is not None and line_with_inline:
                for match in folder_file_re.finditer(line_with_inline):
                    cand_ref = match.group(0).strip()
                    norm_key = _normalize_key(cand_ref)
                    if norm_key in reported_on_line:
                        continue
                    if _is_private_target_ref(config, guard, cand_ref):
                        continue
                    if not _target_exists_public(
                        cand_ref,
                        source_path=src_path,
                        config=config,
                        guard=guard,
                        md_rel_no_ext=md_rel_no_ext,
                        md_rel_with_ext=md_rel_with_ext,
                        md_stems=md_stems,
                        asset_rels=asset_rels,
                        asset_names=asset_names,
                        allow_stem=False,
                    ):
                        reported_on_line.add(norm_key)
                        broken.append(
                            BrokenReference(
                                source=source_rel,
                                target=cand_ref,
                                raw=cand_ref,
                                line=line_no,
                                kind="file_path",
                            )
                        )

        # 4. Task frontmatter `evidence_refs` validation (for public tasks)
        try:
            src_path.resolve().relative_to(tasks_dir_resolved)
            in_tasks = True
        except ValueError:
            in_tasks = False

        if in_tasks:
            fm = parse_frontmatter(normalized)
            ev_refs = fm.data.get("evidence_refs")
            if isinstance(ev_refs, list):
                ev_line_no = 1
                for idx, raw_ln in enumerate(fm_lines, start=1):
                    if raw_ln.strip().lower().startswith("evidence_refs:"):
                        ev_line_no = idx
                        break
                for raw_ref in ev_refs:
                    if not isinstance(raw_ref, str) or not raw_ref.strip():
                        continue
                    cleaned_ref = raw_ref.strip().replace("\\", "/")
                    if _is_private_target_ref(config, guard, cleaned_ref):
                        continue
                    if not _target_exists_public(
                        cleaned_ref,
                        source_path=src_path,
                        config=config,
                        guard=guard,
                        md_rel_no_ext=md_rel_no_ext,
                        md_rel_with_ext=md_rel_with_ext,
                        md_stems=md_stems,
                        asset_rels=asset_rels,
                        asset_names=asset_names,
                        allow_stem=False,
                    ):
                        broken.append(
                            BrokenReference(
                                source=source_rel,
                                target=cleaned_ref,
                                raw=cleaned_ref,
                                line=ev_line_no,
                                kind="evidence_ref",
                            )
                        )

    return tuple(broken)


def _is_closed_heading(heading_title: str) -> bool:
    tokens = re.findall(r"[a-zA-Z]+", heading_title.lower())
    return any(tok in _CLOSED_HEADING_WORDS for tok in tokens)


def _line_marks_task_closed(line: str, task_id: str) -> bool:
    if _CLOSED_CHECKBOX_RE.match(line):
        return True
    if _CLOSED_LINE_PREFIX_RE.match(line):
        return True
    if _CLOSED_INLINE_MARKER_RE.search(line):
        return True
    if re.search(rf"~~[^~]*{re.escape(task_id)}[^~]*~~", line):
        return True
    return False


def _check_closed_task_drift(
    config: VaultConfig,
    guard: PrivacyGuard,
) -> tuple[ClosedTaskDrift, ...]:
    """Flag public `done`/`cancelled` tasks still referenced as active in `state.md` or `handoff.md`."""
    public_tasks = list_tasks(config, include_private=False)
    closed_tasks = [t for t in public_tasks if t.status in ("done", "cancelled")]
    if not closed_tasks:
        return ()

    patterns = [(t, _build_task_id_word_pattern(t.id)) for t in closed_tasks]
    root = config.vault_root.resolve()
    findings: list[ClosedTaskDrift] = []

    check_files: list[Path] = []
    seen: set[Path] = set()
    for p in (config.state_file, config.handoff_file):
        if not p.is_file() or _is_link_or_junction(p):
            continue
        if guard.is_private_file(p) or guard.is_hidden_path(p):
            continue
        resolved = p.resolve()
        if resolved not in seen:
            seen.add(resolved)
            check_files.append(p)

    for src_path in check_files:
        text = guard.read_public_text(src_path)
        if text is None:
            continue
        source_rel = rel_posix(src_path, root)
        normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        all_lines = normalized.split("\n")
        fm_lines, _, fm_closed = split_frontmatter_lines(all_lines)
        body_masked = list(all_lines)
        if fm_lines and fm_closed:
            for i in range(len(fm_lines)):
                body_masked[i] = ""

        cleaned = _strip_fences_and_comments_preserving_lines("\n".join(body_masked))
        in_closed_section_level: int | None = None

        for line_no, line in enumerate(cleaned.split("\n"), start=1):
            stripped = line.strip()
            if not stripped:
                continue

            head_m = _HEADING_RE.match(stripped)
            if head_m:
                level = len(head_m.group(1))
                title = head_m.group(2)
                if in_closed_section_level is not None and level <= in_closed_section_level:
                    in_closed_section_level = None
                if _is_closed_heading(title):
                    in_closed_section_level = level
                continue

            if in_closed_section_level is not None:
                continue

            for task, pat in patterns:
                if not pat.search(line):
                    continue
                if _line_marks_task_closed(line, task.id):
                    continue
                excerpt = " ".join(stripped.split())
                if len(excerpt) > 140:
                    excerpt = excerpt[:137].rstrip() + "..."
                findings.append(
                    ClosedTaskDrift(
                        task_id=task.id,
                        task_status=task.status,
                        task_title=task.title,
                        source=source_rel,
                        line=line_no,
                        excerpt=excerpt,
                    )
                )

    return tuple(findings)


def _parse_frontmatter_timestamp(data: dict[str, Any]) -> datetime | None:
    for key in ("updated_at", "updated", "last_updated", "date"):
        val = data.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        raw = val.strip()
        m_date = _ISO_DATE_ONLY_RE.match(raw)
        if m_date:
            try:
                return datetime(
                    int(m_date.group(1)),
                    int(m_date.group(2)),
                    int(m_date.group(3)),
                    tzinfo=timezone.utc,
                )
            except ValueError:
                continue
        probe = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(probe)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def _has_meaningful_body(body: str) -> bool:
    no_comments = _HTML_COMMENT_RE.sub("", body)
    for line in no_comments.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# "):
            continue
        return True
    return False


def _resolve_record_timestamp(
    path: Path,
    text: str,
    *,
    is_handoff: bool,
) -> tuple[datetime, str]:
    fm = parse_frontmatter(text)
    if is_handoff:
        cards = parse_handoff_cards(fm.body)
        card_dts: list[datetime] = []
        for card in cards:
            try:
                dt = datetime.strptime(card.timestamp, _HANDOFF_TS_FMT).replace(tzinfo=timezone.utc)
                card_dts.append(dt)
            except ValueError:
                continue
        if card_dts:
            return max(card_dts), "handoff_card"

    fm_dt = _parse_frontmatter_timestamp(fm.data)
    if fm_dt is not None:
        return fm_dt, "frontmatter"

    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return mtime, "mtime"


def _check_stale_records(
    config: VaultConfig,
    guard: PrivacyGuard,
    *,
    stale_days: int,
    now: datetime,
) -> tuple[StaleRecord, ...]:
    root = config.vault_root.resolve()
    stale: list[StaleRecord] = []
    threshold_delta = timedelta(days=stale_days)

    targets = (
        (config.handoff_file, True),
        (config.state_file, False),
    )
    seen: set[Path] = set()

    for path, is_handoff in targets:
        if not path.is_file() or _is_link_or_junction(path):
            continue
        if guard.is_private_file(path) or guard.is_hidden_path(path):
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)

        text = guard.read_public_text(path)
        if text is None:
            continue
        fm = parse_frontmatter(text)
        if not _has_meaningful_body(fm.body):
            continue

        last_dt, ts_source = _resolve_record_timestamp(path, text, is_handoff=is_handoff)
        age = now - last_dt
        if age > threshold_delta:
            age_days = max(stale_days, int(age.total_seconds() // 86400))
            stale.append(
                StaleRecord(
                    path=rel_posix(path, root),
                    age_days=age_days,
                    threshold_days=stale_days,
                    last_updated=last_dt.strftime("%Y-%m-%d"),
                    source_of_timestamp=ts_source,
                )
            )

    return tuple(stale)


def run_verify(
    config: VaultConfig,
    *,
    stale_days: int | None = None,
    now: datetime | None = None,
) -> VerifyReport:
    """Run a strictly read-only memory accuracy audit on the vault."""
    threshold = stale_days if stale_days is not None else config.verify.stale_days
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold <= 0:
        raise ValueError(f"stale_days must be a positive integer, got: {threshold!r}")

    guard = PrivacyGuard(config)
    root = config.vault_root.resolve()
    now_dt = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc)

    public_md_files = list(guard.iter_public_markdown())
    target_files = _collect_verify_target_files(config, guard)

    broken_refs = _check_broken_references(config, guard, target_files, public_md_files)
    task_drift = _check_closed_task_drift(config, guard)
    stale_records = _check_stale_records(config, guard, stale_days=threshold, now=now_dt)

    return VerifyReport(
        vault_root=str(root),
        scanned_files=len(target_files),
        stale_days_threshold=threshold,
        broken_references=broken_refs,
        closed_task_drift=task_drift,
        stale_records=stale_records,
    )


def format_verify_report(report: VerifyReport) -> str:
    """Render a concise human-readable report for `metis verify`."""
    status = "ISSUES FOUND" if report.has_issues else "OK"
    lines = [
        f"Metis Verify [{status}]",
        f"Vault: {report.vault_root} ({report.scanned_files} mind/task file(s) audited; stale threshold: {report.stale_days_threshold}d)",
        "",
        f"Broken references: {len(report.broken_references)}",
    ]
    for ref in report.broken_references:
        lines.append(f"  - [{ref.kind}] {ref.source}:{ref.line} -> {ref.target}")

    lines.append(f"Closed-task drift: {len(report.closed_task_drift)}")
    for drift in report.closed_task_drift:
        lines.append(
            f"  - {drift.task_id} ({drift.task_status}) still active in {drift.source}:{drift.line}: {drift.excerpt}"
        )

    lines.append(f"Stale memory records: {len(report.stale_records)}")
    for rec in report.stale_records:
        lines.append(
            f"  - {rec.path} (last updated {rec.last_updated} via {rec.source_of_timestamp}, "
            f"{rec.age_days}d old > {rec.threshold_days}d threshold)"
        )

    return "\n".join(lines)
