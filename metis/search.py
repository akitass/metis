"""Tiered local retrieval for Metis (`wiki/index.md` + out-of-vault SQLite FTS5).

Design invariants:
- Pure Python 3 standard library (`sqlite3` with FTS5).
- Index database lives strictly OUTSIDE the vault (`config.search_db_path`).
- Enforces `PrivacyGuard` at index time, sync time (purges newly-privatized notes),
  and query time (double-checks results so stale caches can never leak secrets).
- Enforces a strict token budget (`config.retrieval.max_tokens` or per-call override).
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from metis.config import VaultConfig
from metis.frontmatter import is_rejected_frontmatter, is_rejected_text, parse_frontmatter
from metis.privacy import PrivacyGuard

SCHEMA_VERSION = "2"
DEFAULT_SMALL_VAULT_THRESHOLD = 40

_HEADING_RE = re.compile(r"(?m)^#\s+(.+?)\s*$")
_QUERY_TOKEN_RE = re.compile(r'"([^"]+)"|([^\s]+)', re.UNICODE)
_WORD_PART_RE = re.compile(r"[^\W_]+", re.UNICODE)


@dataclass(frozen=True)
class IndexStats:
    """Summary of an incremental FTS5 index synchronization."""

    db_path: str
    total_indexed: int
    added: int
    updated: int
    removed: int
    unchanged: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path,
            "total_indexed": self.total_indexed,
            "added": self.added,
            "updated": self.updated,
            "removed": self.removed,
            "unchanged": self.unchanged,
        }


@dataclass(frozen=True)
class SearchHit:
    """A single token-budgeted retrieval result."""

    path: str
    title: str
    snippet: str
    score: float
    estimated_tokens: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "title": self.title,
            "snippet": self.snippet,
            "score": self.score,
            "estimated_tokens": self.estimated_tokens,
        }


@dataclass(frozen=True)
class SearchResponse:
    """Result returned by `search_vault` or `retrieve`."""

    strategy: str  # "wiki_index" or "fts5"
    query: str
    max_tokens: int
    tokens_used: int
    truncated: bool
    total_matches: int
    hits: tuple[SearchHit, ...] = ()
    catalog_text: str = ""
    catalog_path: str = ""
    index_stats: IndexStats | None = None
    also: tuple[str, ...] = ()
    note_language: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "strategy": self.strategy,
            "query": self.query,
            "max_tokens": self.max_tokens,
            "tokens_used": self.tokens_used,
            "truncated": self.truncated,
            "total_matches": self.total_matches,
            "hits": [h.to_dict() for h in self.hits],
        }
        if self.also:
            payload["also"] = list(self.also)
        if self.note_language:
            payload["note_language"] = self.note_language
        if self.catalog_text:
            payload["catalog_path"] = self.catalog_path
            payload["catalog_text"] = self.catalog_text
        if self.index_stats is not None:
            payload["index_stats"] = self.index_stats.to_dict()
        return payload


def estimate_tokens(text: str) -> int:
    """Conservative, zero-dependency token estimate for budget enforcement."""
    stripped = text.strip()
    if not stripped:
        return 0
    char_est = (len(stripped) + 3) // 4
    word_est = len(stripped.split())
    return max(1, char_est, word_est)


def truncate_to_tokens(text: str, max_tokens: int) -> tuple[str, bool]:
    """Truncate `text` so `estimate_tokens(result) <= max_tokens`."""
    if max_tokens <= 0:
        return "", bool(text.strip())
    if estimate_tokens(text) <= max_tokens:
        return text, False

    # Start with a generous character slice and shrink cleanly on whitespace/word boundary.
    char_cap = max(4, max_tokens * 4)
    candidate = text[:char_cap].rstrip()
    words = candidate.split()
    if len(words) > max_tokens:
        words = words[:max_tokens]
        candidate = " ".join(words)

    while candidate and estimate_tokens(candidate + " ...") > max_tokens:
        if " " in candidate:
            candidate = candidate.rsplit(" ", 1)[0]
        else:
            candidate = candidate[:-4]

    if not candidate:
        words = text.split()
        fallback = (words[0] if words else text)[: max(1, max_tokens * 4)]
        while fallback and estimate_tokens(fallback) > max_tokens:
            fallback = fallback[:-1]
        return fallback, True
    return candidate.rstrip() + " ...", True


def _extract_title(rel_path: str, frontmatter_data: dict[str, Any], body: str) -> str:
    raw_title = frontmatter_data.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        return raw_title.strip()
    match = _HEADING_RE.search(body)
    if match:
        return match.group(1).strip()
    return Path(rel_path).stem


def _extract_tags(frontmatter_data: dict[str, Any]) -> str:
    tokens: list[str] = []
    raw_tags = frontmatter_data.get("tags")
    if isinstance(raw_tags, list):
        tokens.extend(str(t).strip() for t in raw_tags if str(t).strip())
    elif isinstance(raw_tags, str) and raw_tags.strip():
        tokens.append(raw_tags.strip())

    kind = str(frontmatter_data.get("kind") or "").strip().lower()
    # Index task metadata (id, status, project, owner) so public tasks are findable by id/project.
    if kind == "task":
        for field_name in ("id", "status", "project", "owner"):
            val = frontmatter_data.get(field_name)
            if isinstance(val, str) and val.strip():
                tokens.append(val.strip())
    # Index person metadata & aliases so public `kind: person` notes match any alias in search & PreInvocation.
    elif kind == "person":
        tokens.append("person")
        for field_name in ("aliases", "alias", "name", "role", "org", "organization"):
            val = frontmatter_data.get(field_name)
            if isinstance(val, list):
                tokens.extend(str(a).strip() for a in val if str(a).strip())
            elif isinstance(val, str) and val.strip():
                tokens.append(val.strip())
    return " ".join(tokens)


def _open_db(config: VaultConfig) -> sqlite3.Connection:
    db_path = config.search_db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    _ensure_schema(conn, config.vault_root.resolve())
    return conn


def _ensure_schema(conn: sqlite3.Connection, vault_root: Path) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()
    if row is not None and row["value"] != SCHEMA_VERSION:
        conn.execute("DROP TABLE IF EXISTS documents_fts")
        conn.execute("DROP TABLE IF EXISTS documents")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            path TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            tags TEXT NOT NULL,
            body TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            rejected INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
            path UNINDEXED,
            title,
            tags,
            body,
            tokenize = 'unicode61 remove_diacritics 2'
        )
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (SCHEMA_VERSION,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('vault_root', ?)",
        (str(vault_root),),
    )
    conn.commit()


def _rel_posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def index_vault(
    config: VaultConfig,
    *,
    force_rebuild: bool = False,
) -> IndexStats:
    """Incrementally sync public vault Markdown notes into the out-of-vault FTS5 index.

    Private notes (`private/`, `privacy.exclude_paths`, `visibility: private`) are
    never indexed and are purged immediately if previously indexed.
    """
    guard = PrivacyGuard(config)
    root = config.vault_root.resolve()
    conn = _open_db(config)
    try:
        if force_rebuild:
            conn.execute("DELETE FROM documents_fts")
            conn.execute("DELETE FROM documents")
            conn.commit()

        existing: dict[str, str] = {
            row["path"]: row["sha256"]
            for row in conn.execute("SELECT path, sha256 FROM documents")
        }

        seen_paths: set[str] = set()
        added = 0
        updated = 0
        unchanged = 0

        for md_path in guard.iter_public_markdown():
            text = guard.read_public_text(md_path)
            if text is None:
                continue

            rel = _rel_posix(md_path, root)
            seen_paths.add(rel)
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

            prev_digest = existing.get(rel)
            if prev_digest == digest:
                unchanged += 1
                continue

            fm = parse_frontmatter(text)
            title = _extract_title(rel, fm.data, fm.body)
            tags = _extract_tags(fm.data)
            body = fm.body.strip()
            rejected_flag = 1 if is_rejected_frontmatter(fm.data) else 0

            if prev_digest is None:
                added += 1
            else:
                updated += 1
                conn.execute("DELETE FROM documents_fts WHERE path = ?", (rel,))

            conn.execute(
                """
                INSERT OR REPLACE INTO documents (path, title, tags, body, sha256, rejected)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (rel, title, tags, body, digest, rejected_flag),
            )
            conn.execute(
                """
                INSERT INTO documents_fts (path, title, tags, body)
                VALUES (?, ?, ?, ?)
                """,
                (rel, title, tags, body),
            )

        stale_paths = sorted(set(existing.keys()) - seen_paths)
        removed = len(stale_paths)
        for stale in stale_paths:
            conn.execute("DELETE FROM documents_fts WHERE path = ?", (stale,))
            conn.execute("DELETE FROM documents WHERE path = ?", (stale,))

        conn.commit()
        total = len(seen_paths)
        return IndexStats(
            db_path=str(config.search_db_path),
            total_indexed=total,
            added=added,
            updated=updated,
            removed=removed,
            unchanged=unchanged,
        )
    finally:
        conn.close()


def _tokenize_query(raw_query: str) -> list[str]:
    """Turn arbitrary user input into safe FTS5 match terms."""
    terms: list[str] = []
    for match in _QUERY_TOKEN_RE.finditer(raw_query.strip()):
        quoted_phrase, bare = match.group(1), match.group(2)
        if quoted_phrase is not None:
            parts = _WORD_PART_RE.findall(quoted_phrase)
            if parts:
                escaped = " ".join(parts).replace('"', '""')
                terms.append(f'"{escaped}"')
        elif bare is not None:
            parts = _WORD_PART_RE.findall(bare)
            for part in parts:
                escaped = part.replace('"', '""')
                if len(escaped) >= 2:
                    terms.append(f'"{escaped}"*')
                else:
                    terms.append(f'"{escaped}"')
    return terms


def _normalize_also_queries(also: tuple[str, ...] | list[str] | str | None) -> tuple[str, ...]:
    if also is None:
        return ()
    raw_list = [also] if isinstance(also, str) else list(also)
    cleaned: list[str] = []
    seen_lower: set[str] = set()
    for item in raw_list:
        if not isinstance(item, str):
            continue
        q = item.strip()
        if not q:
            continue
        key = q.casefold()
        if key not in seen_lower:
            seen_lower.add(key)
            cleaned.append(q)
    return tuple(cleaned)


def _run_fts_query(
    conn: sqlite3.Connection,
    fts_expr: str,
    *,
    limit: int,
    include_rejected: bool = False,
) -> list[sqlite3.Row]:
    if include_rejected:
        sql = """
            SELECT
                documents_fts.path AS path,
                documents_fts.title AS title,
                documents_fts.tags AS tags,
                snippet(documents_fts, 3, '[', ']', ' ... ', 28) AS snippet,
                documents_fts.body AS body,
                bm25(documents_fts, 0.0, 5.0, 2.0, 1.0) AS rank
            FROM documents_fts
            WHERE documents_fts MATCH ?
            ORDER BY rank ASC, documents_fts.path ASC
            LIMIT ?
        """
    else:
        sql = """
            SELECT
                documents_fts.path AS path,
                documents_fts.title AS title,
                documents_fts.tags AS tags,
                snippet(documents_fts, 3, '[', ']', ' ... ', 28) AS snippet,
                documents_fts.body AS body,
                bm25(documents_fts, 0.0, 5.0, 2.0, 1.0) AS rank
            FROM documents_fts
            JOIN documents ON documents.path = documents_fts.path
            WHERE documents_fts MATCH ? AND documents.rejected = 0
            ORDER BY rank ASC, documents_fts.path ASC
            LIMIT ?
        """
    return list(conn.execute(sql, (fts_expr, limit)))


def _run_single_fts_branch(
    conn: sqlite3.Connection,
    raw_query: str,
    *,
    limit: int,
    include_rejected: bool = False,
) -> list[sqlite3.Row]:
    terms = _tokenize_query(raw_query)
    if not terms:
        return []
    and_expr = " AND ".join(terms)
    rows = _run_fts_query(conn, and_expr, limit=limit, include_rejected=include_rejected)
    if not rows and len(terms) > 1:
        or_expr = " OR ".join(terms)
        rows = _run_fts_query(conn, or_expr, limit=limit, include_rejected=include_rejected)
    return rows


def _merge_fts_rows(
    branches: list[list[sqlite3.Row]],
    *,
    limit: int,
) -> list[sqlite3.Row]:
    """Merge rows from primary and `--also` queries without duplicate paths, keeping best rank."""
    best_by_path: dict[str, sqlite3.Row] = {}
    for rows in branches:
        for row in rows:
            path = row["path"]
            existing = best_by_path.get(path)
            if existing is None or float(row["rank"]) < float(existing["rank"]):
                best_by_path[path] = row
    merged = sorted(
        best_by_path.values(),
        key=lambda r: (float(r["rank"]), str(r["path"])),
    )
    return merged[:limit]


def _fit_hits_to_budget(
    rows: list[sqlite3.Row],
    guard: PrivacyGuard,
    *,
    max_tokens: int,
    include_rejected: bool = False,
) -> tuple[tuple[SearchHit, ...], int, bool, int]:
    """Filter results through PrivacyGuard and validity guard, then pack into `max_tokens`."""
    root = guard.config.vault_root.resolve()
    valid_rows: list[sqlite3.Row] = []
    for row in rows:
        candidate = root / row["path"]
        # Defense-in-depth: never leak a file that became private or rejected even if auto_sync=False.
        public_text = guard.read_public_text(candidate)
        if public_text is None:
            continue
        if not include_rejected and is_rejected_text(public_text):
            continue
        valid_rows.append(row)

    total_matches = len(valid_rows)
    hits: list[SearchHit] = []
    tokens_used = 0
    truncated = False

    for row in valid_rows:
        snippet_text = (row["snippet"] or "").strip()
        if not snippet_text:
            snippet_text = (row["body"] or "").strip()[:240]
        if not snippet_text:
            snippet_text = (row["tags"] or "").strip()[:240]
        snippet_text = " ".join(snippet_text.split())

        header_cost = estimate_tokens(f"{row['path']} {row['title']}")
        snippet_cost = estimate_tokens(snippet_text)
        total_cost = header_cost + snippet_cost

        remaining = max_tokens - tokens_used
        if remaining <= 0:
            truncated = True
            break

        if total_cost > remaining:
            if not hits and remaining > header_cost:
                # Always try to fit the top-ranked hit by trimming its snippet to budget.
                trimmed, _ = truncate_to_tokens(snippet_text, remaining - header_cost)
                trimmed_cost = header_cost + estimate_tokens(trimmed)
                if trimmed_cost <= remaining:
                    hits.append(
                        SearchHit(
                            path=row["path"],
                            title=row["title"],
                            snippet=trimmed,
                            score=round(float(row["rank"]), 4),
                            estimated_tokens=trimmed_cost,
                        )
                    )
                    tokens_used += trimmed_cost
                    truncated = True
                    break
            truncated = True
            # Skip oversized entries (e.g. unusually long title) so a shorter hit may still fit.
            if remaining <= header_cost:
                continue
            break

        hits.append(
            SearchHit(
                path=row["path"],
                title=row["title"],
                snippet=snippet_text,
                score=round(float(row["rank"]), 4),
                estimated_tokens=total_cost,
            )
        )
        tokens_used += total_cost

    return tuple(hits), tokens_used, truncated, total_matches


def search_vault(
    config: VaultConfig,
    query: str,
    *,
    also: tuple[str, ...] | list[str] | str = (),
    max_tokens: int | None = None,
    limit: int = 20,
    auto_sync: bool = True,
    include_rejected: bool = False,
) -> SearchResponse:
    """Search public vault notes via out-of-vault SQLite FTS5 within a token budget.

    Optional `also` alternative/cross-language queries are executed under the exact same
    privacy and validity filters and merged without duplicate paths.
    """
    budget = max_tokens if max_tokens is not None else config.retrieval.max_tokens
    if budget <= 0:
        raise ValueError("max_tokens must be a positive integer.")

    stats: IndexStats | None = None
    if auto_sync:
        stats = index_vault(config)

    also_queries = _normalize_also_queries(also)
    all_queries = [q for q in (query.strip(), *also_queries) if q]
    note_lang = config.note_language.strip()

    if not any(_tokenize_query(q) for q in all_queries):
        return SearchResponse(
            strategy="fts5",
            query=query,
            max_tokens=budget,
            tokens_used=0,
            truncated=False,
            total_matches=0,
            hits=(),
            index_stats=stats,
            also=also_queries,
            note_language=note_lang,
        )

    guard = PrivacyGuard(config)
    conn = _open_db(config)
    try:
        branches = [
            _run_single_fts_branch(
                conn,
                q,
                limit=limit,
                include_rejected=include_rejected,
            )
            for q in all_queries
        ]
        rows = _merge_fts_rows(branches, limit=limit) if len(branches) > 1 else (branches[0] if branches else [])

        hits, tokens_used, truncated, total_matches = _fit_hits_to_budget(
            rows,
            guard,
            max_tokens=budget,
            include_rejected=include_rejected,
        )
        return SearchResponse(
            strategy="fts5",
            query=query,
            max_tokens=budget,
            tokens_used=tokens_used,
            truncated=truncated,
            total_matches=total_matches,
            hits=hits,
            index_stats=stats,
            also=also_queries,
            note_language=note_lang,
        )
    finally:
        conn.close()


def read_wiki_catalog(
    config: VaultConfig,
    *,
    query: str = "",
    also: tuple[str, ...] | list[str] | str = (),
    max_tokens: int | None = None,
    include_rejected: bool = False,
) -> SearchResponse:
    """Read (and optionally filter) `wiki/index.md` for lightweight small-vault lookup."""
    budget = max_tokens if max_tokens is not None else config.retrieval.max_tokens
    if budget <= 0:
        raise ValueError("max_tokens must be a positive integer.")

    guard = PrivacyGuard(config)
    index_file = config.wiki_index_file
    also_queries = _normalize_also_queries(also)
    note_lang = config.note_language.strip()

    if index_file is None:
        return SearchResponse(
            strategy="wiki_index",
            query=query,
            max_tokens=budget,
            tokens_used=0,
            truncated=False,
            total_matches=0,
            catalog_path="",
            catalog_text="",
            also=also_queries,
            note_language=note_lang,
        )

    root = config.vault_root.resolve()
    index_rel = _rel_posix(index_file, root)

    text = guard.read_public_text(index_file) if index_file.is_file() else None
    if text is None or (not include_rejected and is_rejected_text(text)):
        return SearchResponse(
            strategy="wiki_index",
            query=query,
            max_tokens=budget,
            tokens_used=0,
            truncated=False,
            total_matches=0,
            catalog_path=index_rel,
            catalog_text="",
            also=also_queries,
            note_language=note_lang,
        )

    fm = parse_frontmatter(text)
    content = fm.body.strip()
    filter_queries = [q for q in (query.strip(), *also_queries) if q]
    if filter_queries:
        all_lines = content.splitlines()
        matched_indices: set[int] = set()
        for fq in filter_queries:
            needles = [p.lower() for p in _WORD_PART_RE.findall(fq)]
            if not needles:
                continue
            branch_idx = [
                idx
                for idx, line in enumerate(all_lines)
                if all(needle in line.lower() for needle in needles)
            ]
            if not branch_idx and len(needles) > 1:
                branch_idx = [
                    idx
                    for idx, line in enumerate(all_lines)
                    if any(needle in line.lower() for needle in needles)
                ]
            matched_indices.update(branch_idx)
        matched_lines = [all_lines[idx] for idx in sorted(matched_indices)]
        content = "\n".join(matched_lines)
        match_count = len(matched_lines)
    else:
        match_count = len([ln for ln in content.splitlines() if ln.strip()])

    fitted, truncated = truncate_to_tokens(content, budget)
    return SearchResponse(
        strategy="wiki_index",
        query=query,
        max_tokens=budget,
        tokens_used=estimate_tokens(fitted),
        truncated=truncated,
        total_matches=match_count,
        catalog_path=index_rel,
        catalog_text=fitted,
        also=also_queries,
        note_language=note_lang,
    )


def retrieve(
    config: VaultConfig,
    query: str = "",
    *,
    also: tuple[str, ...] | list[str] | str = (),
    mode: str = "auto",
    max_tokens: int | None = None,
    limit: int = 20,
    small_vault_threshold: int = DEFAULT_SMALL_VAULT_THRESHOLD,
    auto_sync: bool = True,
    include_rejected: bool = False,
) -> SearchResponse:
    """Tiered retrieval entrypoint: `wiki/index.md` for small/catalog mode, SQLite FTS5 for search."""
    if mode not in ("auto", "index", "fts"):
        raise ValueError(f"Unsupported retrieval mode: {mode!r}. Expected 'auto', 'index', or 'fts'.")

    also_queries = _normalize_also_queries(also)

    if mode == "index":
        return read_wiki_catalog(
            config,
            query=query,
            also=also_queries,
            max_tokens=max_tokens,
            include_rejected=include_rejected,
        )

    if mode == "fts":
        return search_vault(
            config,
            query,
            also=also_queries,
            max_tokens=max_tokens,
            limit=limit,
            auto_sync=auto_sync,
            include_rejected=include_rejected,
        )

    has_query = bool(query.strip() or also_queries)
    # Auto mode:
    # - Empty query on a small vault with an existing `wiki/index.md` -> lightweight catalog (0 DB).
    # - Non-empty query -> incremental SQLite FTS5 for accurate full-text + BM25 snippets.
    if not has_query and config.wiki_index_file is not None and config.wiki_index_file.is_file():
        guard = PrivacyGuard(config)
        public_count = sum(1 for _ in guard.iter_public_markdown())
        if public_count <= small_vault_threshold:
            return read_wiki_catalog(
                config,
                query="",
                max_tokens=max_tokens,
                include_rejected=include_rejected,
            )

    if not has_query:
        return read_wiki_catalog(
            config,
            query="",
            max_tokens=max_tokens,
            include_rejected=include_rejected,
        )

    return search_vault(
        config,
        query,
        also=also_queries,
        max_tokens=max_tokens,
        limit=limit,
        auto_sync=auto_sync,
        include_rejected=include_rejected,
    )


def format_search_response(response: SearchResponse) -> str:
    """Render a compact, human-readable search or catalog response."""
    lines = [
        f"Metis Retrieval [{response.strategy}] "
        f"(tokens: {response.tokens_used}/{response.max_tokens}"
        f"{', truncated' if response.truncated else ''})"
    ]
    if response.strategy == "wiki_index":
        if response.catalog_text:
            lines.append(f"Catalog: {response.catalog_path}")
            lines.append("")
            lines.append(response.catalog_text)
        else:
            lines.append("No matching entries in wiki index.")
        return "\n".join(lines)

    also_part = f" +also={list(response.also)!r}" if response.also else ""
    lines.append(
        f"Query: {response.query!r}{also_part} ({len(response.hits)}/{response.total_matches} shown)"
    )
    if not response.hits:
        lines.append("No matches found.")
        return "\n".join(lines)

    lines.append("")
    for idx, hit in enumerate(response.hits, start=1):
        lines.append(f"{idx}. {hit.title} ({hit.path}) [~{hit.estimated_tokens} tok]")
        lines.append(f"   {hit.snippet}")
    return "\n".join(lines)
