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
# Apostrophe-attached suffixes (ASCII `'` or typographic `’`/`‘`), e.g. Turkish case endings
# in `v0.7.0'dan`, `agent'e`, `Claude’a`: the suffix never becomes a standalone query token.
_APOSTROPHE_SUFFIX_RE = re.compile(r"(?<=[^\W_])['’‘][^\W\d_]+", re.UNICODE)
_STEM_MIN_WORD_LEN = 6
_STEM_MIN_LEN = 4
_STEM_TRIM = 3
# Conservative common Turkish inflection endings (longest first); trimmed once, never
# below `_STEM_MIN_LEN` characters. Falls back to a fixed-length trim otherwise.
_TR_INFLECTION_SUFFIXES: tuple[str, ...] = tuple(
    sorted(
        {
            "lerinden", "larından", "lerinde", "larında", "lerini", "larını", "lerine",
            "larına", "lerin", "ların", "leri", "ları", "ler", "lar",
            "sinden", "sından", "sinde", "sında", "sini", "sını", "sunu", "sünü",
            "sine", "sına", "suna", "süne", "inden", "ından", "inde", "ında",
            "ini", "ını", "unu", "ünü", "ine", "ına", "una", "üne",
            "ndan", "nden", "nin", "nın", "nun", "nün", "dan", "den", "tan", "ten",
            "yla", "yle", "si", "sı", "su", "sü", "yi", "yı", "yu", "yü", "ye", "ya",
        },
        key=lambda suffix: (-len(suffix), suffix),
    )
)

# Zero-dependency conversational stopwords (Turkish + English), matched via `.casefold()`.
_QUERY_STOPWORDS: frozenset[str] = frozenset(
    word.casefold()
    for word in (
        # Turkish
        "ve", "veya", "ya", "yada", "ile", "ise", "bir", "bu", "şu", "o", "bunu", "şunu",
        "onu", "bunun", "onun", "için", "icin", "de", "da", "ki", "mi", "mı", "mu", "mü",
        "ama", "fakat", "ancak", "lakin", "gibi", "daha", "çok", "cok", "en", "var", "yok",
        "olan", "olarak", "kadar", "sonra", "önce", "once", "ben", "sen", "biz", "siz",
        "onlar", "beni", "bana", "bize", "size", "ne", "neyi", "nasıl", "nasil", "neden",
        "niye", "hangi", "tamam", "evet", "hayır", "hayir", "şimdi", "simdi", "her", "hep",
        "hem", "ise", "diye", "yani", "artık", "hadi", "lütfen", "lutfen", "bile", "sadece",
        "itibaren", "üzere", "uzere", "göre", "gore", "ayrıca", "zaten", "işte",
        # English
        "a", "an", "the", "and", "or", "but", "nor", "for", "with", "without", "this",
        "that", "these", "those", "from", "into", "onto", "about", "of", "to", "in", "on",
        "at", "by", "as", "is", "be", "been", "being", "am", "it", "its", "have", "has",
        "had", "do", "does", "did", "are", "was", "were", "will", "would", "can", "could",
        "should", "shall", "may", "might", "must", "what", "which", "who", "whom", "how",
        "why", "when", "where", "i", "me", "my", "we", "our", "you", "your", "he", "she",
        "they", "them", "their", "there", "here", "then", "than", "so", "if", "not", "no",
        "yes", "ok", "okay", "please", "let", "lets", "just", "also", "very", "some", "any",
        "all", "now",
    )
)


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


def water_fill_allocations(needs: list[int], weights: list[float], available: int) -> list[int]:
    """Distribute `available` tokens by weight; sections needing less than their share
    take only what they need and their unused headroom flows to the remaining sections."""
    allocs = [0] * len(needs)
    active = [i for i in range(len(needs)) if needs[i] > 0]
    pool = max(0, available)
    while active:
        total_w = sum(weights[i] for i in active) or 1.0
        satisfied = [i for i in active if needs[i] <= pool * (weights[i] / total_w)]
        if not satisfied:
            for i in active:
                allocs[i] = int(pool * (weights[i] / total_w))
            break
        for i in satisfied:
            allocs[i] = needs[i]
            pool -= needs[i]
        active = [i for i in active if i not in satisfied]
    return allocs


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
    try:
        conn.row_factory = sqlite3.Row
        _ensure_schema(conn, config.vault_root.resolve())
    except BaseException:
        conn.close()
        raise
    return conn


_SANDBOX_DB_ERRORS = (sqlite3.OperationalError, sqlite3.DatabaseError, PermissionError, OSError)


def _open_db_readonly(config: VaultConfig) -> sqlite3.Connection:
    """Open the persistent index strictly read-only (`?mode=ro`), never executing any write.

    Raises `sqlite3.OperationalError` when the DB is missing, unreadable, or lacks valid
    `documents` / `documents_fts` tables (or the bundled SQLite lacks FTS5).
    """
    db_path = config.search_db_path
    if not db_path.is_file():
        raise sqlite3.OperationalError(f"search index not found: {db_path}")
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is None or row["value"] != SCHEMA_VERSION:
            raise sqlite3.OperationalError("search index schema is missing or outdated")
        # Probe both tables (and FTS5 availability) with zero writes.
        conn.execute("SELECT path FROM documents LIMIT 1").fetchall()
        conn.execute("SELECT path FROM documents_fts LIMIT 1").fetchall()
    except BaseException:
        conn.close()
        raise
    return conn


def _open_in_memory_db(config: VaultConfig) -> sqlite3.Connection:
    """Build an ephemeral `:memory:` FTS5 index of public notes (zero disk writes).

    Uses the exact same `PrivacyGuard`, rejection flag, title, and tag pipeline as
    `index_vault`, so private notes never enter the in-memory index either.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        _ensure_schema(conn, config.vault_root.resolve())
        _sync_public_notes(conn, config, existing={})
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn


def _open_query_db(config: VaultConfig) -> sqlite3.Connection:
    """Open the query connection: persistent RW -> persistent `?mode=ro` -> `:memory:`.

    Workspace-restricted agent sandboxes may block writes (or reads) outside the vault;
    retrieval must still work there without crashing.
    """
    try:
        return _open_db(config)
    except _SANDBOX_DB_ERRORS:
        pass
    try:
        return _open_db_readonly(config)
    except _SANDBOX_DB_ERRORS:
        pass
    return _open_in_memory_db(config)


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


def _sync_public_notes(
    conn: sqlite3.Connection,
    config: VaultConfig,
    *,
    existing: dict[str, str],
) -> tuple[set[str], int, int, int]:
    """Upsert every public Markdown note into `documents` / `documents_fts`.

    Returns `(seen_paths, added, updated, unchanged)`. Private notes are never read.
    """
    guard = PrivacyGuard(config)
    root = config.vault_root.resolve()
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
    return seen_paths, added, updated, unchanged


def index_vault(
    config: VaultConfig,
    *,
    force_rebuild: bool = False,
) -> IndexStats:
    """Incrementally sync public vault Markdown notes into the out-of-vault FTS5 index.

    Private notes (`private/`, `privacy.exclude_paths`, `visibility: private`) are
    never indexed and are purged immediately if previously indexed.
    """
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

        seen_paths, added, updated, unchanged = _sync_public_notes(
            conn, config, existing=existing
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


def _conservative_stem(word: str) -> str:
    """Trim one common Turkish inflection suffix, else `word[:max(4, len - 3)]`."""
    folded = word.casefold()
    if len(folded) == len(word):
        for suffix in _TR_INFLECTION_SUFFIXES:
            if folded.endswith(suffix) and len(word) - len(suffix) >= _STEM_MIN_LEN:
                return word[: len(word) - len(suffix)]
    return word[: max(_STEM_MIN_LEN, len(word) - _STEM_TRIM)]


def _bare_word_concept(word: str) -> str:
    """FTS5 expression for one bare word, with a conservative stem prefix for long words.

    Agglutinative inflections (e.g. Turkish `projesini`, `geliştirmeler`) still match their
    root notes: `("projesini"* OR "proje"*)`.
    """
    escaped = word.replace('"', '""')
    if len(word) < 2:
        return f'"{escaped}"'
    if len(word) >= _STEM_MIN_WORD_LEN:
        stem = _conservative_stem(word)
        stem_escaped = stem.replace('"', '""')
        return f'("{escaped}"* OR "{stem_escaped}"*)'
    return f'"{escaped}"*'


def _tokenize_query(raw_query: str) -> list[str]:
    """Turn arbitrary (conversational) user input into safe FTS5 concept expressions.

    - Quoted phrases (`"..."`) are preserved verbatim as exact phrase concepts.
    - Compound bare tokens (`T-PUB-1`, `v0.7.0`) become a single phrase concept.
    - Apostrophe-attached suffixes (`v0.7.0'dan`, `agent'e`, `Claude’a`) are stripped.
    - 1-character bare tokens are dropped when any >= 2-character token exists.
    - TR/EN conversational stopwords are dropped when any other concept remains.
    Returns one FTS5 expression per distinct concept (to be combined with AND / OR).
    """
    phrases: list[str] = []
    words: list[str] = []
    seen_words: set[str] = set()
    for match in _QUERY_TOKEN_RE.finditer(raw_query.strip()):
        quoted_phrase, bare = match.group(1), match.group(2)
        if quoted_phrase is not None:
            parts = _WORD_PART_RE.findall(quoted_phrase)
            if parts:
                escaped = " ".join(parts).replace('"', '""')
                phrase_expr = f'"{escaped}"'
                if phrase_expr not in phrases:
                    phrases.append(phrase_expr)
        elif bare is not None:
            cleaned = _APOSTROPHE_SUFFIX_RE.sub("", bare)
            parts = _WORD_PART_RE.findall(cleaned)
            if len(parts) > 1:
                # Compound identifiers (`T-PUB-1`, `v0.7.0`, `file_path`) stay one phrase
                # concept so their 1-char parts never become standalone noise tokens.
                escaped = " ".join(parts).replace('"', '""')
                compound_expr = f'"{escaped}"*' if len(parts[-1]) >= 2 else f'"{escaped}"'
                if compound_expr not in phrases:
                    phrases.append(compound_expr)
                continue
            for part in parts:
                key = part.casefold()
                if key not in seen_words:
                    seen_words.add(key)
                    words.append(part)

    if phrases or any(len(w) >= 2 for w in words):
        words = [w for w in words if len(w) >= 2]
    content_words = [w for w in words if w.casefold() not in _QUERY_STOPWORDS]
    if content_words or phrases:
        words = content_words

    return [*phrases, *(_bare_word_concept(w) for w in words)]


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


def _count_concept_matches(
    conn: sqlite3.Connection,
    concepts: list[str],
    paths: list[str],
) -> dict[str, int]:
    """Count how many distinct query concepts each candidate path matches (read-only)."""
    counts = {path: 0 for path in paths}
    if not paths:
        return counts
    chunk_size = 400
    for concept in concepts:
        for start in range(0, len(paths), chunk_size):
            chunk = paths[start : start + chunk_size]
            placeholders = ", ".join("?" for _ in chunk)
            sql = (
                "SELECT DISTINCT path FROM documents_fts "
                f"WHERE documents_fts MATCH ? AND path IN ({placeholders})"
            )
            for row in conn.execute(sql, (concept, *chunk)):
                if row[0] in counts:
                    counts[row[0]] += 1
    return counts


def _run_single_fts_branch(
    conn: sqlite3.Connection,
    raw_query: str,
    *,
    limit: int,
    include_rejected: bool = False,
) -> list[dict[str, Any]]:
    """Strict AND across concepts; on zero rows fall back to OR re-ranked by concept coverage.

    Each returned row carries `coverage` (fraction of query concepts matched, 0..1) so a note
    matching 3 distinct concepts outranks a long note repeating 1 common token many times.
    """
    concepts = _tokenize_query(raw_query)
    if not concepts:
        return []
    and_expr = " AND ".join(concepts)
    rows = _run_fts_query(conn, and_expr, limit=limit, include_rejected=include_rejected)
    if rows or len(concepts) <= 1:
        return [{**dict(row), "coverage": 1.0} for row in rows]

    pool = max(limit * 3, 30)
    or_expr = " OR ".join(concepts)
    candidates = _run_fts_query(conn, or_expr, limit=pool, include_rejected=include_rejected)
    counts = _count_concept_matches(conn, concepts, [str(r["path"]) for r in candidates])
    ranked = sorted(
        candidates,
        key=lambda r: (-counts.get(str(r["path"]), 0), float(r["rank"]), str(r["path"])),
    )
    total = len(concepts)
    return [
        {**dict(row), "coverage": counts.get(str(row["path"]), 0) / total}
        for row in ranked[:limit]
    ]


def _merge_key(row: dict[str, Any]) -> tuple[float, float, str]:
    return (-float(row.get("coverage", 1.0)), float(row["rank"]), str(row["path"]))


def _merge_fts_rows(
    branches: list[list[dict[str, Any]]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Merge rows from primary and `--also` queries without duplicate paths.

    Keeps each path's best (highest concept coverage, then best BM25 rank) row.
    """
    best_by_path: dict[str, dict[str, Any]] = {}
    for rows in branches:
        for row in rows:
            path = row["path"]
            existing = best_by_path.get(path)
            if existing is None or _merge_key(row) < _merge_key(existing):
                best_by_path[path] = row
    merged = sorted(best_by_path.values(), key=_merge_key)
    return merged[:limit]


def _fit_hits_to_budget(
    rows: list[dict[str, Any]],
    guard: PrivacyGuard,
    *,
    max_tokens: int,
    include_rejected: bool = False,
) -> tuple[tuple[SearchHit, ...], int, bool, int]:
    """Filter results through PrivacyGuard and validity guard, then pack into `max_tokens`."""
    root = guard.config.vault_root.resolve()
    valid_rows: list[dict[str, Any]] = []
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
        try:
            stats = index_vault(config)
        except _SANDBOX_DB_ERRORS:
            # Sandboxed agents may block out-of-vault writes; retrieval must not crash.
            stats = None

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
    conn = _open_query_db(config)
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
