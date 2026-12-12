"""Zero-token vault health check (`lint` / `doctor`).

Runs deterministically with Python 3 standard library only (0 LLM calls),
resolves all paths from `config.toml`, and strictly honors `PrivacyGuard`.

Checks performed:
1. Unprocessed notes waiting in the configured `inbox` directory.
2. Pending user-approval proposals in the configured `mind.proposals` file.
3. Broken `[[wikilink]]` references across public vault Markdown notes
   (informational in append-only history: `paths.stream` and `compact.archive_dir`).
4. Sync drift between public pages in `wiki` and the `wiki/index.md` catalog.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from metis.config import VaultConfig
from metis.frontmatter import parse_frontmatter
from metis.privacy import PrivacyGuard

_FENCED_CODE_RE = re.compile(r"(?m)^[ \t]*(```|~~~).*?^[ \t]*\1[ \t]*$", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_WIKILINK_RE = re.compile(r"!?\[\[([^\[\]\n]+)\]\]")
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\n]+)\)")

_EXTERNAL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


@dataclass(frozen=True)
class BrokenLink:
    """A wikilink whose target does not exist in the public vault."""

    source: str
    target: str
    raw: str
    line: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "raw": self.raw,
            "line": self.line,
        }


@dataclass(frozen=True)
class WikiIndexDrift:
    """Sync comparison between `wiki/` pages and `wiki/index.md`."""

    index_path: str
    index_exists: bool
    wiki_page_count: int
    missing_from_index: tuple[str, ...] = ()
    stale_in_index: tuple[str, ...] = ()
    disabled: bool = False

    @property
    def has_drift(self) -> bool:
        if self.disabled:
            return False
        if not self.index_exists and self.wiki_page_count > 0:
            return True
        return bool(self.missing_from_index or self.stale_in_index)


@dataclass(frozen=True)
class LintReport:
    """Structured result of running a 0-token vault lint/doctor check."""

    vault_root: str
    scanned_files: int
    inbox_pending: tuple[str, ...] = ()
    proposals_pending: tuple[str, ...] = ()
    broken_links: tuple[BrokenLink, ...] = ()
    wiki_index: WikiIndexDrift = field(
        default_factory=lambda: WikiIndexDrift(
            index_path="wiki/index.md",
            index_exists=False,
            wiki_page_count=0,
        )
    )
    # Broken links in append-only history; informational, never a health issue.
    historical_broken_links: tuple[BrokenLink, ...] = ()

    @property
    def inbox_count(self) -> int:
        return len(self.inbox_pending)

    @property
    def proposals_count(self) -> int:
        return len(self.proposals_pending)

    @property
    def has_issues(self) -> bool:
        """True if structural health issues (broken links or index drift) exist."""
        return bool(self.broken_links) or self.wiki_index.has_drift

    @property
    def has_pending(self) -> bool:
        """True if inbox items or approval proposals are waiting for review."""
        return bool(self.inbox_pending or self.proposals_pending)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": not self.has_issues,
            "vault_root": self.vault_root,
            "scanned_files": self.scanned_files,
            "inbox": {
                "count": self.inbox_count,
                "files": list(self.inbox_pending),
            },
            "proposals": {
                "count": self.proposals_count,
                "items": list(self.proposals_pending),
            },
            "broken_links": [item.to_dict() for item in self.broken_links],
            "historical_broken_links": [
                item.to_dict() for item in self.historical_broken_links
            ],
            "wiki_index": {
                "disabled": self.wiki_index.disabled,
                "index_path": self.wiki_index.index_path,
                "index_exists": self.wiki_index.index_exists,
                "wiki_page_count": self.wiki_index.wiki_page_count,
                "has_drift": self.wiki_index.has_drift,
                "missing_from_index": list(self.wiki_index.missing_from_index),
                "stale_in_index": list(self.wiki_index.stale_in_index),
            },
        }


def _rel_posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _strip_code_preserving_lines(text: str) -> str:
    """Replace fenced code blocks, HTML comments, and inline code while preserving newlines."""

    def _keep_newlines(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    cleaned = _FENCED_CODE_RE.sub(_keep_newlines, text)
    cleaned = _HTML_COMMENT_RE.sub(_keep_newlines, cleaned)
    cleaned = _INLINE_CODE_RE.sub("", cleaned)
    return cleaned


def _parse_wikilink_target(raw_inner: str) -> str:
    """Extract the note/file target from `target#heading|alias` syntax."""
    target = raw_inner.split("|", 1)[0].strip()
    target = target.split("#", 1)[0].strip()
    if target.startswith("./"):
        target = target[2:]
    return target.replace("\\", "/").strip("/")


def _normalize_key(value: str) -> str:
    return value.strip().replace("\\", "/").strip("/").lower()


def _iter_public_assets(guard: PrivacyGuard) -> tuple[set[str], set[str]]:
    """Index non-Markdown public attachment files (e.g. PNG/PDF) for embed resolution."""
    root = guard.config.vault_root.resolve()
    rel_keys: set[str] = set()
    name_keys: set[str] = set()

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for dname in sorted(dirnames):
            if dname.startswith("."):
                continue
            subdir = current / dname
            if guard.is_private_path(subdir):
                continue
            kept.append(dname)
        dirnames[:] = kept

        for fname in filenames:
            if fname.startswith(".") or fname.lower().endswith(".md"):
                continue
            fpath = current / fname
            if guard.is_private_path(fpath):
                continue
            rel = _rel_posix(fpath, root)
            rel_keys.add(_normalize_key(rel))
            name_keys.add(fname.lower())

    return rel_keys, name_keys


def _count_pending_proposals(guard: PrivacyGuard) -> tuple[str, ...]:
    """Return pending proposal items from the configured proposals file."""
    from metis.proposals import _parse_proposals_text

    proposals_file = guard.config.proposals_file
    if not proposals_file.is_file():
        return ()

    text = guard.read_public_text(proposals_file)
    if text is None:
        return ()

    pending = [
        item.summary
        for item in _parse_proposals_text(text)
        if item.status == "pending"
    ]
    return tuple(pending)


def _check_broken_links(
    guard: PrivacyGuard,
    public_md_files: list[Path],
) -> tuple[BrokenLink, ...]:
    """Find broken `[[wikilink]]` targets across all public Markdown files."""
    root = guard.config.vault_root.resolve()

    # Build public note target lookup tables (Obsidian resolves by relative path or stem).
    md_rel_no_ext: set[str] = set()
    md_rel_with_ext: set[str] = set()
    md_stems: set[str] = set()

    for md_path in public_md_files:
        rel = _rel_posix(md_path, root)
        rel_lower = _normalize_key(rel)
        md_rel_with_ext.add(rel_lower)
        if rel_lower.endswith(".md"):
            md_rel_no_ext.add(rel_lower[:-3])
        md_stems.add(md_path.stem.lower())

    asset_rels, asset_names = _iter_public_assets(guard)

    broken: list[BrokenLink] = []
    for md_path in public_md_files:
        text = guard.read_public_text(md_path)
        if text is None:
            continue

        cleaned = _strip_code_preserving_lines(text)
        source_rel = _rel_posix(md_path, root)

        for line_no, line in enumerate(cleaned.split("\n"), start=1):
            for match in _WIKILINK_RE.finditer(line):
                raw_inner = match.group(1)
                target = _parse_wikilink_target(raw_inner)
                if not target:
                    # Same-file heading/block reference like `[[#Section]]`.
                    continue

                key = _normalize_key(target)
                key_no_md = key[:-3] if key.endswith(".md") else key

                if "/" in key:
                    suffix_no_md = f"/{key_no_md}"
                    suffix_with_ext = f"/{key}"
                    exists = (
                        key in md_rel_with_ext
                        or key_no_md in md_rel_no_ext
                        or any(p.endswith(suffix_no_md) for p in md_rel_no_ext)
                        or key in asset_rels
                        or any(a.endswith(suffix_with_ext) for a in asset_rels)
                    )
                else:
                    exists = (
                        key_no_md in md_stems
                        or key in md_rel_with_ext
                        or key in asset_names
                    )

                if not exists:
                    broken.append(
                        BrokenLink(
                            source=source_rel,
                            target=target,
                            raw=match.group(0),
                            line=line_no,
                        )
                    )

    return tuple(broken)


def _split_historical_links(
    config: VaultConfig,
    links: tuple[BrokenLink, ...],
) -> tuple[tuple[BrokenLink, ...], tuple[BrokenLink, ...]]:
    """Split links into (live, historical) by whether their source is append-only history.

    Daily logs and compacted archives are never rewritten, so a link there goes stale
    as soon as its target note is removed and cannot be repaired by the user.
    """
    root = config.vault_root.resolve()
    history_dirs = (config.stream_dir.resolve(), config.compact_archive_dir.resolve())

    live: list[BrokenLink] = []
    historical: list[BrokenLink] = []
    for link in links:
        source = root / link.source
        is_history = any(source.is_relative_to(folder) for folder in history_dirs)
        (historical if is_history else live).append(link)
    return tuple(live), tuple(historical)


def _extract_index_targets(index_text: str) -> list[str]:
    """Extract wikilink and relative Markdown link targets from `wiki/index.md`."""
    fm = parse_frontmatter(index_text)
    cleaned = _strip_code_preserving_lines(fm.body)

    targets: list[str] = []
    for match in _WIKILINK_RE.finditer(cleaned):
        target = _parse_wikilink_target(match.group(1))
        if target:
            targets.append(target)

    for match in _MD_LINK_RE.finditer(cleaned):
        href = match.group(1).strip()
        if not href or href.startswith("#") or _EXTERNAL_SCHEME_RE.match(href):
            continue
        # Strip optional title (`path.md "title"`), anchor, and URL encoding.
        href = href.split()[0].split("#", 1)[0].split("?", 1)[0]
        href = unquote(href).replace("\\", "/")
        if href.startswith("./"):
            href = href[2:]
        href = href.strip("/")
        if href:
            targets.append(href)

    return targets


def _check_wiki_index(guard: PrivacyGuard) -> WikiIndexDrift:
    """Compare public pages in `wiki_dir` against references in `wiki/index.md`."""
    cfg = guard.config
    index_file = cfg.wiki_index_file
    if index_file is None:
        return WikiIndexDrift(
            index_path="",
            index_exists=False,
            wiki_page_count=0,
            disabled=True,
        )

    root = cfg.vault_root.resolve()
    wiki_dir = cfg.wiki_dir
    index_rel = _rel_posix(index_file, root)
    wiki_dir_rel = _rel_posix(wiki_dir, root)

    wiki_pages: list[Path] = []
    if wiki_dir.is_dir():
        for path in guard.iter_public_markdown(wiki_dir):
            if path.resolve() == index_file.resolve():
                continue
            wiki_pages.append(path)

    if not index_file.is_file():
        missing = tuple(_rel_posix(p, root) for p in wiki_pages)
        return WikiIndexDrift(
            index_path=index_rel,
            index_exists=False,
            wiki_page_count=len(wiki_pages),
            missing_from_index=missing,
            stale_in_index=(),
        )

    index_text = guard.read_public_text(index_file)
    if index_text is None:
        return WikiIndexDrift(
            index_path=index_rel,
            index_exists=False,
            wiki_page_count=len(wiki_pages),
            missing_from_index=tuple(_rel_posix(p, root) for p in wiki_pages),
            stale_in_index=(),
        )

    # Map possible link forms -> canonical vault-relative POSIX path for each wiki page.
    canonical_pages = [_rel_posix(p, root) for p in wiki_pages]
    lookup: dict[str, set[str]] = {}

    def _register(key: str, canonical: str) -> None:
        lookup.setdefault(_normalize_key(key), set()).add(canonical)

    for page_path, canonical in zip(wiki_pages, canonical_pages):
        rel_to_wiki = page_path.resolve().relative_to(wiki_dir.resolve()).as_posix()
        rel_to_wiki_no_ext = rel_to_wiki[:-3] if rel_to_wiki.lower().endswith(".md") else rel_to_wiki
        canonical_no_ext = canonical[:-3] if canonical.lower().endswith(".md") else canonical

        _register(canonical, canonical)
        _register(canonical_no_ext, canonical)
        _register(rel_to_wiki, canonical)
        _register(rel_to_wiki_no_ext, canonical)
        _register(page_path.stem, canonical)
        _register(page_path.name, canonical)

    referenced_pages: set[str] = set()
    stale_entries: list[str] = []
    seen_stale: set[str] = set()

    for raw_target in _extract_index_targets(index_text):
        key = _normalize_key(raw_target)
        key_no_md = key[:-3] if key.endswith(".md") else key

        # Ignore explicit links to non-wiki vault folders (e.g. `02-projects/...`).
        if "/" in key and not key.startswith(f"{_normalize_key(wiki_dir_rel)}/"):
            # Could still be a wiki-relative subdir like `concepts/rag`; check lookup first.
            matches = lookup.get(key) or lookup.get(key_no_md)
            if matches:
                referenced_pages.update(matches)
                continue
            # If the target actually exists elsewhere in the public vault, do not flag as stale wiki entry.
            candidate_outside = (root / raw_target)
            candidate_outside_md = (root / f"{raw_target}.md")
            if (
                (candidate_outside.is_file() and not guard.is_private_file(candidate_outside))
                or (candidate_outside_md.is_file() and not guard.is_private_file(candidate_outside_md))
            ):
                continue

        matches = lookup.get(key) or lookup.get(key_no_md)
        if matches:
            referenced_pages.update(matches)
        else:
            if raw_target not in seen_stale:
                seen_stale.add(raw_target)
                stale_entries.append(raw_target)

    missing_from_index = tuple(
        canonical for canonical in canonical_pages if canonical not in referenced_pages
    )

    return WikiIndexDrift(
        index_path=index_rel,
        index_exists=True,
        wiki_page_count=len(wiki_pages),
        missing_from_index=missing_from_index,
        stale_in_index=tuple(stale_entries),
    )


def run_lint(config: VaultConfig) -> LintReport:
    """Run all 0-token health checks on the vault described by `config`."""
    guard = PrivacyGuard(config)
    root = config.vault_root.resolve()

    public_md_files = list(guard.iter_public_markdown())
    inbox_files = (
        tuple(_rel_posix(p, root) for p in guard.iter_public_markdown(config.inbox_dir))
        if config.inbox_dir.is_dir()
        else ()
    )
    proposals = _count_pending_proposals(guard)
    broken, historical_broken = _split_historical_links(
        config, _check_broken_links(guard, public_md_files)
    )
    wiki_index = _check_wiki_index(guard)

    return LintReport(
        vault_root=str(root),
        scanned_files=len(public_md_files),
        inbox_pending=inbox_files,
        proposals_pending=proposals,
        broken_links=broken,
        historical_broken_links=historical_broken,
        wiki_index=wiki_index,
    )


def format_lint_report(report: LintReport) -> str:
    """Render a compact, human-readable summary of a `LintReport`."""
    status = "ISSUES FOUND" if report.has_issues else "OK"
    lines = [
        f"Metis Doctor [{status}]",
        f"Vault: {report.vault_root} ({report.scanned_files} public notes scanned)",
        "",
        f"Inbox pending: {report.inbox_count}",
    ]
    for path in report.inbox_pending:
        lines.append(f"  - {path}")

    lines.append(f"Proposals awaiting approval: {report.proposals_count}")
    for item in report.proposals_pending:
        lines.append(f"  - {item}")

    lines.append(f"Broken wikilinks: {len(report.broken_links)}")
    for link in report.broken_links:
        lines.append(f"  - {link.source}:{link.line} -> {link.raw}")
    if report.historical_broken_links:
        lines.append(
            f"Broken wikilinks in history: {len(report.historical_broken_links)} "
            "(informational; append-only logs and archives)"
        )

    wi = report.wiki_index
    if wi.disabled:
        lines.append("Wiki index: disabled")
    elif not wi.index_exists and wi.wiki_page_count > 0:
        lines.append(
            f"Wiki index drift: MISSING ({wi.index_path} not found; {wi.wiki_page_count} wiki pages unindexed)"
        )
    elif wi.has_drift:
        lines.append(
            f"Wiki index drift: {len(wi.missing_from_index)} missing, {len(wi.stale_in_index)} stale ({wi.index_path})"
        )
        for path in wi.missing_from_index:
            lines.append(f"  - missing from index: {path}")
        for entry in wi.stale_in_index:
            lines.append(f"  - stale index entry: {entry}")
    else:
        lines.append(f"Wiki index sync: OK ({wi.wiki_page_count} pages indexed)")

    return "\n".join(lines)
