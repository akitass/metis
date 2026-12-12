"""Source-linked `metis checkpoint` and `metis brief` engine (v0.4.0).

Design invariants:
- Pure Python 3 standard library only.
- Zero new top-level vault folders: stores structured JSONL records on-demand at
  `<stream>/checkpoints.jsonl` (created only on first write), or at the device shard
  `<stream>/checkpoints.<device>.jsonl` when `[hooks].shard_stream_by_device = true`.
- Readers always merge the base ledger with every device shard, deduplicating by
  `event_id` and ordering chronologically, regardless of the sharding flag.
- Fail-closed privacy & secret boundaries:
  - Redacts detected API keys, tokens, PEM blocks, and credential assignments from summaries.
  - Never stores private (`private/`, `privacy.exclude_paths`, `visibility: private`),
    hidden dot-paths, or vault-escaping paths in `refs`; records only `private_refs_count`.
  - Validates `--link` strictly to `http://` / `https://` without embedded credentials.
- Idempotent by `event_id`: repeated submissions with the same `event_id` return the
  existing record without duplicating entries.
- `metis brief` is strictly read-only and merges recent checkpoints with `mind/handoff.md`.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

from metis._io import atomic_write_text, rel_posix
from metis.config import VaultConfig
from metis.frontmatter import parse_frontmatter
from metis.handoff import HandoffCard, parse_handoff_cards
from metis.localtime import format_local_time, local_day, to_local
from metis.privacy import PrivacyGuard
from metis.tasks import summarize_open_tasks

DEFAULT_BRIEF_DAYS = 7
DEFAULT_HARNESS_NAME = "manual"
DAILY_OUTCOMES_NOTICE = "Agent-authored checkpoint claims; verify against linked sources."

_DAILY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WIKILINK_UNSAFE_RE = re.compile(r"[\[\]|#\r\n]")
_WIKILINK_EMBED_RE = re.compile(r"!?\[\[([^\[\]\n]+)\]\]")
_INLINE_MD_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:\.?[\\/])?([A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*\.md)(?=$|[\s\"'`)\],;.:?!#|])",
    re.IGNORECASE,
)
_OFF_THE_RECORD_RE = re.compile(r"\boff[\s-]+the[\s-]+record\b", re.IGNORECASE)

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----",
    re.MULTILINE,
)
_KNOWN_SECRET_RE = re.compile(
    r"(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|glpat-[A-Za-z0-9_-]{16,}"
    r")"
)
_KV_SECRET_RE = re.compile(
    r"(?i)((?<![A-Za-z0-9])(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|"
    r"client[_-]?secret|private[_-]?key|password|passwd|pwd|secret|token)\s*[:=]\s*)"
    r"(\"[^\"\n]{6,}\"|'[^'\n]{6,}'|[^\s\"'`,;)]{6,})"
)
_BEARER_SECRET_RE = re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9_\-./+=]{12,})")
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@]+)@")
_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)(?:^|[?&#])(?:api[_-]?key|auth[_-]?token|access[_-]?token|client[_-]?secret|"
    r"token|secret|password|passwd|key)="
)
_WHITESPACE_RE = re.compile(r"\s+")
_SAFE_TOKEN_RE = re.compile(r"[^a-zA-Z0-9._:/-]+")


@dataclass(frozen=True)
class CheckpointRecord:
    """Single source-linked checkpoint persisted in `<stream>/checkpoints.jsonl`."""

    event_id: str
    timestamp: str
    harness: str
    session: str
    summary: str
    refs: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    private_refs_count: int = 0
    redacted_secrets: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "harness": self.harness,
            "session": self.session,
            "summary": self.summary,
            "refs": list(self.refs),
            "links": list(self.links),
            "private_refs_count": self.private_refs_count,
            "redacted_secrets": self.redacted_secrets,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CheckpointRecord | None:
        if not isinstance(data, dict):
            return None
        event_id = str(data.get("event_id") or "").strip()
        timestamp = str(data.get("timestamp") or "").strip()
        summary = str(data.get("summary") or "").strip()
        if not event_id or not timestamp or not summary:
            return None
        harness = str(data.get("harness") or DEFAULT_HARNESS_NAME).strip() or DEFAULT_HARNESS_NAME
        session = str(data.get("session") or "").strip()
        raw_refs = data.get("refs")
        refs = (
            tuple(str(r).strip() for r in raw_refs if isinstance(r, str) and r.strip())
            if isinstance(raw_refs, list)
            else ()
        )
        raw_links = data.get("links")
        links = (
            tuple(str(u).strip() for u in raw_links if isinstance(u, str) and u.strip())
            if isinstance(raw_links, list)
            else ()
        )
        try:
            priv_count = max(0, int(data.get("private_refs_count", 0)))
        except (TypeError, ValueError):
            priv_count = 0
        try:
            red_count = max(0, int(data.get("redacted_secrets", 0)))
        except (TypeError, ValueError):
            red_count = 0
        return cls(
            event_id=event_id,
            timestamp=timestamp,
            harness=harness,
            session=session,
            summary=summary,
            refs=refs,
            links=links,
            private_refs_count=priv_count,
            redacted_secrets=red_count,
        )


@dataclass(frozen=True)
class CheckpointWriteResult:
    """Result of recording a checkpoint via `record_checkpoint`."""

    record: CheckpointRecord
    checkpoints_file: str
    created: bool
    duplicate: bool
    daily_log_file: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoints_file": self.checkpoints_file,
            "daily_log_file": self.daily_log_file,
            "created": self.created,
            "duplicate": self.duplicate,
            "record": self.record.to_dict(),
        }


@dataclass(frozen=True)
class BriefReport:
    """Read-only 'where did we leave off?' brief combining checkpoints and handoff cards."""

    vault_root: str
    vault_name: str
    days: int
    generated_at: str
    checkpoints: tuple[CheckpointRecord, ...] = ()
    handoff_cards: tuple[HandoffCard, ...] = ()
    open_tasks: dict[str, int] = field(
        default_factory=lambda: {"active": 0, "blocked": 0, "waiting": 0}
    )
    private_refs_count: int = 0
    handoff_file_exists: bool = False
    checkpoints_file_exists: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "vault_root": self.vault_root,
            "vault_name": self.vault_name,
            "days": self.days,
            "generated_at": self.generated_at,
            "checkpoint_count": len(self.checkpoints),
            "handoff_count": len(self.handoff_cards),
            "open_tasks": dict(self.open_tasks),
            "private_refs_count": self.private_refs_count,
            "handoff_file_exists": self.handoff_file_exists,
            "checkpoints_file_exists": self.checkpoints_file_exists,
            "handoff_cards": [card.to_dict() for card in self.handoff_cards],
            "checkpoints": [rec.to_dict() for rec in self.checkpoints],
        }


def redact_secrets(text: str) -> tuple[str, int]:
    """Redact API keys, tokens, PEM private keys, and credential assignments from `text`."""
    count = 0

    def _sub_pem(_m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return "[REDACTED_PRIVATE_KEY]"

    out = _PEM_BLOCK_RE.sub(_sub_pem, text)

    def _sub_url_cred(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"{m.group(1)}[REDACTED]@"

    out = _URL_CRED_RE.sub(_sub_url_cred, out)

    def _sub_known(_m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return "[REDACTED]"

    out = _KNOWN_SECRET_RE.sub(_sub_known, out)

    def _sub_kv(m: re.Match[str]) -> str:
        nonlocal count
        val = m.group(2).strip("\"'")
        if val in ("[REDACTED]", "[REDACTED_PRIVATE_KEY]", "[REDACTED_PRIVATE_PATH]"):
            return m.group(0)
        count += 1
        return f"{m.group(1)}[REDACTED]"

    out = _KV_SECRET_RE.sub(_sub_kv, out)

    def _sub_bearer(m: re.Match[str]) -> str:
        nonlocal count
        if m.group(2) in ("[REDACTED]", "[REDACTED_PRIVATE_KEY]", "[REDACTED_PRIVATE_PATH]"):
            return m.group(0)
        count += 1
        return f"{m.group(1)}[REDACTED]"

    out = _BEARER_SECRET_RE.sub(_sub_bearer, out)
    return out, count


def _is_link_or_junction(path: Path) -> bool:
    is_junc = getattr(path, "is_junction", None)
    return path.is_symlink() or (callable(is_junc) and bool(is_junc()))


def _redact_inline_private_paths(
    config: VaultConfig,
    text: str,
    *,
    guard: PrivacyGuard | None = None,
) -> tuple[str, int]:
    """Redact mentions of configured private folders, excluded files, or `visibility: private` notes."""
    root = config.vault_root.resolve()
    active_guard = guard if guard is not None else PrivacyGuard(config)
    prefixes: list[str] = []
    for priv in config.private_paths:
        try:
            rel = priv.resolve().relative_to(root).as_posix().strip("/")
        except (OSError, ValueError):
            continue
        if rel and rel not in prefixes:
            prefixes.append(rel)

    count = 0
    out = text

    def _repl(_m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return "[REDACTED_PRIVATE_PATH]"

    for prefix in sorted(prefixes, key=len, reverse=True):
        # Support both `/` and `\` separators inside nested configured paths (e.g. `areas\health`).
        sep_escaped = r"[\\/]".join(re.escape(part) for part in prefix.split("/"))
        # Boundary after an excluded file/path (including trailing punctuation, anchors `#`, or wikilink pipes `|`).
        end_boundary = r"(?=$|[\s\"'`)\],;.:?!#|])"
        # Optional Windows/POSIX/extended-length path prefix preceding the private folder/file.
        path_lead = r"(?:(?:[\\\/]{2}\?[\\\/])?(?:[A-Za-z]:)?(?:[\\\/][^\s\"'`)\],;:|#]*)*[\\\/]|\.[\\\/])"

        if "/" in prefix or prefix.lower().endswith(".md"):
            pattern = re.compile(
                rf"(?<![A-Za-z0-9_.-])(?:{path_lead})?{sep_escaped}(?:[\\/][^\s\"'`)\],;:|#]+)*{end_boundary}",
                re.IGNORECASE,
            )
            out = pattern.sub(_repl, out)
        else:
            # 1) `<prefix>/<subpath>` (with optional leading path, e.g. `private/diary.md` or `C:\vault\private\diary.md`)
            p_sub = re.compile(
                rf"(?<![A-Za-z0-9_.-])(?:{path_lead})?{sep_escaped}(?:[\\/][^\s\"'`)\],;:|#]+)+",
                re.IGNORECASE,
            )
            out = p_sub.sub(_repl, out)
            # 2) Leading-slash / `./` / full-path bare directory mention (e.g. `./private`, `/private`, `C:\vault\private`, `\\?\C:\vault\private`)
            p_bare_path = re.compile(
                rf"(?<![A-Za-z0-9_.-]){path_lead}{sep_escaped}(?:[\\/])?{end_boundary}",
                re.IGNORECASE,
            )
            out = p_bare_path.sub(_repl, out)
            # 3) Backticked bare private directory mention (e.g. `` `private` `` or `` `private/` ``)
            p_backtick = re.compile(
                rf"`{sep_escaped}[\\/]?`",
                re.IGNORECASE,
            )
            out = p_backtick.sub(_repl, out)

    # Also catch inline vault-relative `.md` or `[[wikilink]]` references to existing `visibility: private` notes.
    def _is_existing_visibility_private_note(raw_candidate: str) -> bool:
        cleaned = raw_candidate.strip().replace("\\", "/").lstrip("./").strip("/")
        if not cleaned or ":" in cleaned or ".." in Path(cleaned).parts:
            return False
        cand = root / cleaned
        if cand.is_file() and cand.suffix.lower() == ".md":
            return active_guard.is_private_file(cand)
        if not cleaned.lower().endswith(".md"):
            cand_md = root / f"{cleaned}.md"
            if cand_md.is_file():
                return active_guard.is_private_file(cand_md)
        return False

    def _repl_md(m: re.Match[str]) -> str:
        nonlocal count
        if _is_existing_visibility_private_note(m.group(1)):
            count += 1
            return "[REDACTED_PRIVATE_PATH]"
        return m.group(0)

    out = _INLINE_MD_PATH_RE.sub(_repl_md, out)

    def _repl_wl(m: re.Match[str]) -> str:
        nonlocal count
        inner = m.group(1).split("|", 1)[0].split("#", 1)[0].strip()
        if _is_existing_visibility_private_note(inner):
            count += 1
            return "[REDACTED_PRIVATE_PATH]"
        return m.group(0)

    out = _WIKILINK_EMBED_RE.sub(_repl_wl, out)
    return out, count


def validate_checkpoint_link(raw_link: str) -> str:
    """Validate that a checkpoint link is a clean `http://` or `https://` URL without credentials."""
    if not isinstance(raw_link, str) or not raw_link.strip():
        raise ValueError("Checkpoint link must be a non-empty URL string.")
    link = raw_link.strip()
    if any(ch.isspace() or ord(ch) < 0x20 for ch in link):
        raise ValueError(f"Checkpoint link contains whitespace or control characters: {raw_link!r}")
    parsed = urlparse(link)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Checkpoint link must use http:// or https:// with a valid host, got: {raw_link!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Checkpoint link must not contain embedded credentials.")
    if (
        _KNOWN_SECRET_RE.search(link)
        or _SENSITIVE_QUERY_RE.search(parsed.query)
        or _SENSITIVE_QUERY_RE.search(parsed.fragment)
    ):
        raise ValueError("Checkpoint link appears to contain a secret or credential token.")
    return link


def _classify_ref(
    config: VaultConfig,
    guard: PrivacyGuard,
    raw_ref: str,
) -> tuple[str | None, bool]:
    """Return `(normalized_public_ref, is_private)` for a single `--ref` value (fail-closed)."""
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        return None, False
    cleaned = raw_ref.strip().replace("\\", "/")
    if "\x00" in cleaned or "\r" in cleaned or "\n" in cleaned:
        return None, True

    root = config.vault_root.resolve()
    path_only = cleaned.split("#", 1)[0].strip()
    if not path_only:
        return None, True

    cand = Path(path_only)
    win_drive = PureWindowsPath(path_only).drive
    is_abs = cand.is_absolute() or path_only.startswith("/") or bool(cand.anchor) or bool(win_drive)
    if not is_abs and ":" in path_only:
        return None, True
    if is_abs and ":" in path_only[len(win_drive) :]:
        return None, True

    try:
        if is_abs:
            target = cand
        else:
            stripped = path_only
            while stripped.startswith("./"):
                stripped = stripped[2:]
            target = root / stripped
    except (OSError, ValueError):
        return None, True

    # Fail-closed privacy & boundary checks: private paths, hidden dot-paths, escapes, or private frontmatter.
    if guard.is_private_path(target) or guard.is_hidden_path(target):
        return None, True

    try:
        resolved = target.resolve()
        rel_str = resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None, True

    if any(part.startswith(".") for part in Path(rel_str).parts):
        return None, True

    if target.exists() or target.is_symlink():
        if target.is_dir():
            md_target = root / f"{rel_str}.md"
            if md_target.exists() or md_target.is_symlink():
                if md_target.is_dir() or guard.is_private_file(md_target):
                    return None, True if (not md_target.is_dir()) else False
                return rel_str, False
            return None, False
        if resolved.suffix.lower() == ".md":
            if guard.is_private_file(target):
                return None, True
        else:
            # Binary/non-Markdown assets cannot carry YAML frontmatter; enforce path/hidden boundaries.
            if guard.is_private_path(resolved) or guard.is_hidden_path(resolved):
                return None, True
    else:
        # Also check with `.md` suffix in case ref omitted extension (e.g. `02-projects/secret`).
        md_target = root / f"{rel_str}.md"
        if (md_target.exists() or md_target.is_symlink()) and guard.is_private_file(md_target):
            return None, True

    return rel_str, False


def _parse_iso_timestamp(raw_ts: str) -> datetime | None:
    if not raw_ts:
        return None
    normalized = raw_ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        dt.astimezone(timezone.utc)
    except OverflowError:
        # Callers compare in UTC; a date outside the supported range counts as unparseable.
        return None
    return dt


def _assert_checkpoints_file_public(
    config: VaultConfig,
    guard: PrivacyGuard,
    path: Path | None = None,
) -> Path:
    path = config.checkpoints_file if path is None else path
    if guard.is_private_path(path) or guard.is_hidden_path(path):
        raise ValueError("Configured checkpoints file resolves inside a private or hidden path.")
    if path.exists() or path.is_symlink():
        if path.is_dir():
            raise ValueError(f"Checkpoints file path is a directory: {path}")
        if path.is_symlink() and not guard.is_within_vault(path):
            raise ValueError(f"Checkpoints file symlink escapes vault: {path}")
    return path


def _load_existing_checkpoints(path: Path) -> list[CheckpointRecord]:
    if not path.is_file():
        return []
    records: list[CheckpointRecord] = []
    raw_text = path.read_text(encoding="utf-8-sig")
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        rec = CheckpointRecord.from_dict(parsed)
        if rec is not None:
            records.append(rec)
    return records


def _is_public_ledger_file(guard: PrivacyGuard, path: Path) -> bool:
    """Return True if a JSONL ledger file is a public, in-vault regular file."""
    if guard.is_private_path(path) or guard.is_hidden_path(path):
        return False
    if not path.is_file():
        return False
    if path.is_symlink() and not guard.is_within_vault(path):
        return False
    if guard.is_private_file(path):
        return False
    return True


def load_checkpoint_records(
    config: VaultConfig,
    guard: PrivacyGuard | None = None,
) -> list[CheckpointRecord]:
    """Merge `checkpoints.jsonl` with every `checkpoints.<device>.jsonl` shard.

    Only public in-vault ledger files are read. Records are ordered chronologically
    (oldest first; unparseable timestamps last, in file order) and deduplicated by
    `event_id`, keeping the earliest occurrence.
    """
    active_guard = guard if guard is not None else PrivacyGuard(config)
    keyed: list[tuple[tuple[int, datetime, int, int], CheckpointRecord]] = []
    for file_idx, ledger in enumerate(config.checkpoint_ledger_files):
        if not _is_public_ledger_file(active_guard, ledger):
            continue
        try:
            records = _load_existing_checkpoints(ledger)
        except (OSError, UnicodeDecodeError):
            continue
        for line_idx, rec in enumerate(records):
            dt = _parse_iso_timestamp(rec.timestamp)
            if dt is None:
                key = (1, datetime.min.replace(tzinfo=timezone.utc), file_idx, line_idx)
            else:
                key = (0, dt.astimezone(timezone.utc), file_idx, line_idx)
            keyed.append((key, rec))
    keyed.sort(key=lambda item: item[0])

    seen: set[str] = set()
    merged: list[CheckpointRecord] = []
    for _key, rec in keyed:
        if rec.event_id in seen:
            continue
        seen.add(rec.event_id)
        merged.append(rec)
    return merged


def _resolve_and_guard_external_input_path(
    config: VaultConfig,
    file_path: str | Path,
    *,
    label: str,
) -> Path:
    """Anchor a CLI input path to `cwd` and fail closed if it touches private/hidden vault files."""
    raw_path = Path(file_path).expanduser()
    abs_path = raw_path if raw_path.is_absolute() else (Path.cwd() / raw_path)
    guard = PrivacyGuard(config)

    in_vault_lexical = guard._reanchor_to_vault_root(abs_path) is not None
    in_vault_resolved = guard.is_within_vault(abs_path)
    if in_vault_lexical or in_vault_resolved:
        if guard.is_private_path(abs_path) or guard.is_hidden_path(abs_path):
            raise ValueError(f"{label} resolves inside a private/hidden vault path: {file_path!r}")
        if (abs_path.exists() or abs_path.is_symlink()) and (
            abs_path.is_dir() or guard.is_private_file(abs_path)
        ):
            raise ValueError(f"{label} is private or unreadable: {file_path!r}")
    return abs_path


def load_checkpoint_input_file(config: VaultConfig, file_path: str | Path) -> dict[str, Any]:
    """Read a JSON checkpoint payload file (fail-closed if it is a private vault file)."""
    abs_path = _resolve_and_guard_external_input_path(
        config, file_path, label="Checkpoint input file"
    )
    try:
        text = abs_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Could not read checkpoint input file {file_path!r}: {exc}") from exc
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"Invalid JSON in checkpoint input file {file_path!r}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Checkpoint input file {file_path!r} must contain a JSON object.")
    return data


def read_summary_file(config: VaultConfig, file_path: str | Path) -> str:
    """Read a UTF-8 summary text file (fail-closed if it is a private vault file)."""
    abs_path = _resolve_and_guard_external_input_path(config, file_path, label="Summary file")
    try:
        return abs_path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Could not read summary file {file_path!r}: {exc}") from exc


def _format_ref_for_daily_markdown(root: Path, ref: str) -> str:
    """Render an existing public `.md` ref as an Obsidian `[[wikilink]]`, or inline code otherwise."""
    clean = ref.strip().replace("\\", "/").strip("/")
    if not clean:
        return ""
    safe_code = clean.replace("`", "")
    if _WIKILINK_UNSAFE_RE.search(clean):
        return f"`{safe_code}`"

    target = root / clean
    if target.is_file():
        basename = clean.rsplit("/", 1)[-1]
        if basename.lower().endswith(".md") and len(basename) > 3:
            return f"[[{clean[:-3]}]]"
        # Non-Markdown files (config.toml, .py, .png, Makefile, etc.) render as inline code
        # so Obsidian never displays unresolved wikilinks.
        return f"`{safe_code}`"

    md_target = root / f"{clean}.md"
    if md_target.is_file():
        return f"[[{clean}]]"

    # Nonexistent ref or directory: use inline code so `metis lint` / `metis doctor --strict` stay green.
    return f"`{safe_code}`"


def _daily_log_device(config: VaultConfig, device_slug: str | None) -> str | None:
    """Device suffix for daily outcome logs (`None` keeps the shared `YYYY-MM-DD.md`)."""
    if not config.hooks.shard_stream_by_device:
        return None
    return config.stream_device_slug(device_slug)


def _resolve_daily_log_path(
    config: VaultConfig,
    guard: PrivacyGuard,
    day_str: str,
    device: str | None = None,
) -> Path | None:
    """Return a validated public `<stream>/YYYY-MM-DD[.<device>].md` path, or `None` if unsafe/private."""
    if not _DAILY_DATE_RE.match(day_str):
        return None
    root = config.vault_root.resolve()
    stream_dir = config.stream_dir
    daily_name = f"{day_str}.{device}.md" if device else f"{day_str}.md"
    daily_path = stream_dir / daily_name
    # Fail closed on symlinks/junctions at daily_path or any ancestor directory inside vault_root.
    if _is_link_or_junction(daily_path) or _is_link_or_junction(stream_dir):
        return None
    cur = stream_dir.parent
    while cur != root and root in cur.parents:
        if _is_link_or_junction(cur):
            return None
        cur = cur.parent
    if guard.is_private_path(daily_path) or guard.is_hidden_path(daily_path):
        return None
    if daily_path.exists():
        if daily_path.is_dir():
            return None
        if guard.is_private_file(daily_path):
            return None
    return daily_path


def _sanitize_markdown_body_line(text: str) -> str:
    """Keep a free-form checkpoint summary safe for Markdown & `metis lint` (no broken wikilinks/headings/comments)."""
    out = _WHITESPACE_RE.sub(" ", text).strip()
    # Wrap any free-form `[[...]]` in inline code so `metis lint` does not flag summary text as broken wikilinks.
    out = _WIKILINK_EMBED_RE.sub(lambda m: f"`{m.group(0).replace('`', '')}`", out)
    # Prevent unclosed HTML comment injection.
    out = out.replace("<!--", "&lt;!--")
    # Prevent summary text from starting a synthetic Markdown heading.
    if out.startswith("#"):
        out = "\\" + out
    return out


def _sanitize_markdown_link(url: str) -> str:
    """Percent-encode brackets in validated URLs so `[[...]]` cannot confuse `metis lint`."""
    return url.replace("[", "%5B").replace("]", "%5D")


def _append_daily_checkpoint_markdown(
    config: VaultConfig,
    guard: PrivacyGuard,
    record: CheckpointRecord,
    *,
    device_slug: str | None = None,
) -> str | None:
    """Append a human-readable checkpoint entry to `<stream>/YYYY-MM-DD[.<device>].md` (fail-closed on privacy)."""
    parsed_ts = _parse_iso_timestamp(record.timestamp)
    if parsed_ts is None:
        return None
    local_dt = to_local(config, parsed_ts)
    day_str = local_dt.strftime("%Y-%m-%d")

    daily_path = _resolve_daily_log_path(
        config, guard, day_str, _daily_log_device(config, device_slug)
    )
    if daily_path is None:
        return None

    root = config.vault_root.resolve()
    # Defense-in-depth: re-verify refs against PrivacyGuard and sanitize summary/event_id/harness.
    safe_refs: list[str] = []
    had_private_ref = False
    for raw_ref in record.refs:
        pub, is_priv = _classify_ref(config, guard, raw_ref)
        if is_priv:
            had_private_ref = True
        elif pub and pub not in safe_refs:
            safe_refs.append(pub)

    safe_links: list[str] = []
    for raw_link in record.links:
        try:
            valid = validate_checkpoint_link(raw_link)
        except ValueError:
            continue
        encoded_link = _sanitize_markdown_link(valid)
        if encoded_link not in safe_links:
            safe_links.append(encoded_link)

    safe_summary, _ = redact_secrets(record.summary)
    safe_summary, inline_priv = _redact_inline_private_paths(config, safe_summary, guard=guard)

    # Never write private-only or off-the-record checkpoints into public `stream/YYYY-MM-DD.md`
    # (which is indexed by FTS5 and read by `metis distill`).
    if _summary_declares_private_or_off_record(config, safe_summary):
        return None
    if not safe_refs and (
        had_private_ref
        or record.private_refs_count > 0
        or inline_priv > 0
        or "[REDACTED_PRIVATE_PATH]" in safe_summary
    ):
        return None

    safe_summary = _sanitize_markdown_body_line(safe_summary)

    raw_event_id, _ = redact_secrets(record.event_id)
    raw_event_id, _ = _redact_inline_private_paths(config, raw_event_id, guard=guard)
    clean_event_id = (
        _WHITESPACE_RE.sub(" ", raw_event_id.replace("`", "").replace("[", "").replace("]", "")).strip()
        or "checkpoint"
    )
    raw_harness, _ = redact_secrets(record.harness)
    raw_harness, _ = _redact_inline_private_paths(config, raw_harness, guard=guard)
    clean_harness = _WHITESPACE_RE.sub(
        " ", raw_harness.replace("`", "").replace("[", "").replace("]", "")
    ).strip()
    heading = f"## {format_local_time(local_dt)} · {clean_event_id}"
    if clean_harness:
        heading = f"{heading} ({clean_harness})"

    entry_lines = [heading, "", safe_summary]
    meta_lines: list[str] = []
    if safe_refs:
        formatted_refs = list(
            dict.fromkeys(
                rendered
                for ref in safe_refs
                if (rendered := _format_ref_for_daily_markdown(root, ref))
            )
        )
        if formatted_refs:
            meta_lines.append(f"- Sources: {', '.join(formatted_refs)}")
    if safe_links:
        meta_lines.append(f"- Links: {', '.join(safe_links)}")
    if meta_lines:
        entry_lines.extend(["", *meta_lines])
    entry_block = "\n".join(entry_lines)

    header = f"# Daily Outcomes — {day_str}\n\n> {DAILY_OUTCOMES_NOTICE}"
    if daily_path.is_file():
        existing = (
            daily_path.read_text(encoding="utf-8-sig")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            .rstrip("\n")
        )
        # Extra idempotency guard: avoid duplicating an entry with the same event heading.
        if heading in existing.splitlines():
            return rel_posix(daily_path, root)
        if existing.strip():
            new_content = f"{existing}\n\n{entry_block}\n"
        else:
            new_content = f"{header}\n\n{entry_block}\n"
    else:
        new_content = f"{header}\n\n{entry_block}\n"

    atomic_write_text(daily_path, new_content)
    return rel_posix(daily_path, root)


def _summary_declares_private_or_off_record(config: VaultConfig, text: str) -> bool:
    if not text or not text.strip():
        return False
    if _OFF_THE_RECORD_RE.search(text):
        return True
    vis_values = {
        "private",
        *(v.strip().lower() for v in config.privacy.private_visibility_values if v and v.strip()),
    }
    vis_alt = "|".join(re.escape(v) for v in sorted(vis_values))
    return bool(
        re.search(
            rf"\bvisibility\s*:\s*(?:\[[^\]]*\b(?:{vis_alt})\b[^\]]*\]|['\"]?(?:{vis_alt})['\"]?(?![a-z0-9_-]))",
            text,
            re.IGNORECASE,
        )
    )


def get_latest_public_checkpoint(
    config: VaultConfig,
    *,
    guard: PrivacyGuard | None = None,
) -> CheckpointRecord | None:
    """Return the latest privacy-safe public checkpoint across all checkpoint ledgers, or `None`.

    Strictly read-only and fail-closed on privacy: never returns private refs,
    and skips records whose refs/paths are exclusively private or violate
    `PrivacyGuard` boundaries.
    """
    for rec in iter_public_checkpoints(config, guard=guard):
        return rec
    return None


def _load_public_checkpoint_records(
    config: VaultConfig,
    guard: PrivacyGuard,
) -> list[CheckpointRecord]:
    """Load raw records from every public in-vault checkpoint ledger (base + device shards)."""
    return load_checkpoint_records(config, guard)


def list_checkpoint_sessions(
    config: VaultConfig,
    *,
    guard: PrivacyGuard | None = None,
) -> set[str]:
    """Return lowercased session identifiers present in public checkpoint ledgers (base + shards)."""
    active_guard = guard if guard is not None else PrivacyGuard(config)
    return {
        rec.session.strip().lower()
        for rec in _load_public_checkpoint_records(config, active_guard)
        if rec.session.strip()
    }


def iter_public_checkpoints(
    config: VaultConfig,
    *,
    guard: PrivacyGuard | None = None,
) -> Iterator[CheckpointRecord]:
    """Yield privacy-sanitized public checkpoints newest-first (same filters as `SessionStart`)."""
    active_guard = guard if guard is not None else PrivacyGuard(config)
    raw_records = _load_public_checkpoint_records(config, active_guard)
    if not raw_records:
        return

    indexed: list[tuple[datetime, int, CheckpointRecord]] = []
    for idx, rec in enumerate(raw_records):
        dt = _parse_iso_timestamp(rec.timestamp)
        if dt is not None:
            indexed.append((dt.astimezone(timezone.utc), idx, rec))
    if not indexed:
        return

    indexed.sort(key=lambda item: (item[0], item[1]), reverse=True)

    for _dt, _idx, rec in indexed:
        safe_refs: list[str] = []
        hidden_count = rec.private_refs_count
        had_private_ref = False
        for ref in rec.refs:
            pub, is_priv = _classify_ref(config, active_guard, ref)
            if is_priv:
                hidden_count += 1
                had_private_ref = True
            elif pub and pub not in safe_refs:
                safe_refs.append(pub)

        sanitized_summary, sec_hits = redact_secrets(rec.summary)
        sanitized_summary, inline_priv = _redact_inline_private_paths(
            config, sanitized_summary, guard=active_guard
        )
        sanitized_event_id, id_sec = redact_secrets(rec.event_id)
        sanitized_event_id, id_priv = _redact_inline_private_paths(
            config, sanitized_event_id, guard=active_guard
        )
        sanitized_harness, h_sec = redact_secrets(rec.harness)
        sanitized_harness, h_priv = _redact_inline_private_paths(
            config, sanitized_harness, guard=active_guard
        )
        hidden_count += inline_priv + id_priv + h_priv
        total_sec = rec.redacted_secrets + sec_hits + id_sec + h_sec

        # Skip records referencing off-the-record/visibility:private or whose refs/context are purely private.
        if (
            _summary_declares_private_or_off_record(config, sanitized_summary)
            or _summary_declares_private_or_off_record(config, sanitized_event_id)
            or _summary_declares_private_or_off_record(config, sanitized_harness)
        ):
            continue
        if not safe_refs and (
            had_private_ref
            or hidden_count > 0
            or "[REDACTED_PRIVATE_PATH]" in sanitized_summary
            or "[REDACTED_PRIVATE_PATH]" in sanitized_event_id
            or "[REDACTED_PRIVATE_PATH]" in sanitized_harness
        ):
            continue

        safe_links: list[str] = []
        for raw_link in rec.links:
            try:
                safe_links.append(validate_checkpoint_link(raw_link))
            except ValueError:
                continue

        yield CheckpointRecord(
            event_id=sanitized_event_id,
            timestamp=rec.timestamp,
            harness=sanitized_harness,
            session=rec.session,
            summary=sanitized_summary,
            refs=tuple(safe_refs),
            links=tuple(safe_links),
            private_refs_count=hidden_count,
            redacted_secrets=total_sec,
        )


def record_checkpoint(
    config: VaultConfig,
    *,
    summary: str,
    harness: str = DEFAULT_HARNESS_NAME,
    event_id: str | None = None,
    session: str = "",
    refs: tuple[str, ...] | list[str] = (),
    links: tuple[str, ...] | list[str] = (),
    timestamp: str | None = None,
    now: datetime | None = None,
    device_slug: str | None = None,
) -> CheckpointWriteResult:
    """Record a source-linked checkpoint (idempotent by `event_id` across all ledgers).

    Writes to `<stream>/checkpoints.jsonl`, or to `<stream>/checkpoints.<device>.jsonl`
    when `[hooks].shard_stream_by_device = true`.
    """
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("Checkpoint summary must be a non-empty string.")

    guard = PrivacyGuard(config)
    _assert_checkpoints_file_public(config, guard)
    checkpoints_path = _assert_checkpoints_file_public(
        config, guard, config.checkpoints_write_file(device_slug)
    )
    root = config.vault_root.resolve()
    checkpoints_rel = rel_posix(checkpoints_path, root)

    clean_harness = _SAFE_TOKEN_RE.sub("", (harness or DEFAULT_HARNESS_NAME).strip().lower()) or DEFAULT_HARNESS_NAME
    clean_session = _SAFE_TOKEN_RE.sub("", (session or "").strip())[:64]

    # Redact secrets and inline private paths in summary.
    clean_summary_raw = _WHITESPACE_RE.sub(" ", summary.strip())
    redacted_summary, secret_hits = redact_secrets(clean_summary_raw)
    redacted_summary, inline_priv_hits = _redact_inline_private_paths(config, redacted_summary, guard=guard)

    # Classify refs (fail-closed on private/hidden/escaping paths).
    public_refs: list[str] = []
    private_refs_count = inline_priv_hits
    for raw_ref in refs:
        pub, is_priv = _classify_ref(config, guard, raw_ref)
        if is_priv:
            private_refs_count += 1
        elif pub and pub not in public_refs:
            public_refs.append(pub)

    # Strictly validate links (`http://` / `https://` only, no secrets/credentials).
    validated_links: list[str] = []
    for raw_link in links:
        valid = validate_checkpoint_link(raw_link)
        if valid not in validated_links:
            validated_links.append(valid)

    # Resolve timestamp.
    if timestamp and timestamp.strip():
        parsed_ts = _parse_iso_timestamp(timestamp.strip())
        if parsed_ts is None:
            raise ValueError(f"Invalid ISO-8601 checkpoint timestamp: {timestamp!r}")
        iso_ts = parsed_ts.astimezone(timezone.utc).isoformat()
    else:
        ts_dt = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc)
        iso_ts = ts_dt.isoformat()

    # Resolve or derive deterministic `event_id`.
    if event_id is not None and event_id.strip():
        resolved_event_id = event_id.strip()
        if any(ch.isspace() or ord(ch) < 0x20 for ch in resolved_event_id):
            raise ValueError(f"Checkpoint event_id must not contain whitespace or control chars: {event_id!r}")
    else:
        day_prefix = iso_ts[:10]
        seed = "\n".join(
            [
                day_prefix,
                clean_harness,
                clean_session,
                redacted_summary,
                ",".join(public_refs),
                ",".join(validated_links),
            ]
        )
        resolved_event_id = f"chk-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"

    existing_records = load_checkpoint_records(config, guard)
    if checkpoints_path.is_file() and not _is_public_ledger_file(guard, checkpoints_path):
        existing_records = [*existing_records, *_load_existing_checkpoints(checkpoints_path)]
    for existing in existing_records:
        if existing.event_id == resolved_event_id:
            existing_daily_rel: str | None = None
            existing_dt = _parse_iso_timestamp(existing.timestamp)
            if existing_dt is not None:
                # Entries written before v0.10.2 live under the UTC date.
                day_keys = dict.fromkeys(
                    [
                        local_day(config, existing_dt),
                        existing_dt.astimezone(timezone.utc).strftime("%Y-%m-%d"),
                    ]
                )
                clean_eid = _WHITESPACE_RE.sub(
                    " ", existing.event_id.replace("`", "").replace("[", "").replace("]", "")
                ).strip()
                devices = list(dict.fromkeys([_daily_log_device(config, device_slug), None]))
                for day_key, device in itertools.product(day_keys, devices):
                    cand_daily = _resolve_daily_log_path(config, guard, day_key, device)
                    if cand_daily is None or not cand_daily.is_file():
                        continue
                    cand_text = cand_daily.read_text(encoding="utf-8-sig")
                    if clean_eid and f"· {clean_eid}" in cand_text:
                        existing_daily_rel = rel_posix(cand_daily, root)
                        break
            return CheckpointWriteResult(
                record=existing,
                checkpoints_file=checkpoints_rel,
                created=False,
                duplicate=True,
                daily_log_file=existing_daily_rel,
            )

    record = CheckpointRecord(
        event_id=resolved_event_id,
        timestamp=iso_ts,
        harness=clean_harness,
        session=clean_session,
        summary=redacted_summary,
        refs=tuple(public_refs),
        links=tuple(validated_links),
        private_refs_count=private_refs_count,
        redacted_secrets=secret_hits,
    )

    existing_raw_lines: list[str] = []
    if checkpoints_path.is_file():
        existing_raw_lines = [
            line for line in checkpoints_path.read_text(encoding="utf-8-sig").splitlines() if line.strip()
        ]
    new_line = json.dumps(record.to_dict(), ensure_ascii=False)
    atomic_write_text(checkpoints_path, "\n".join([*existing_raw_lines, new_line]) + "\n")

    daily_log_rel = _append_daily_checkpoint_markdown(
        config, guard, record, device_slug=device_slug
    )

    return CheckpointWriteResult(
        record=record,
        checkpoints_file=checkpoints_rel,
        created=True,
        duplicate=False,
        daily_log_file=daily_log_rel,
    )


def build_brief(
    config: VaultConfig,
    *,
    days: int = DEFAULT_BRIEF_DAYS,
    now: datetime | None = None,
) -> BriefReport:
    """Build a read-only 'where did we leave off?' brief from recent checkpoints and `mind/handoff.md`."""
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        raise ValueError(f"--days must be a positive integer, got: {days!r}")

    guard = PrivacyGuard(config)
    now_dt = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = now_dt - timedelta(days=days)

    _assert_checkpoints_file_public(config, guard)
    checkpoints_exists = bool(config.checkpoint_ledger_files)
    recent_checkpoints: list[CheckpointRecord] = []
    total_private_refs = 0

    if checkpoints_exists:
        for rec in load_checkpoint_records(config, guard):
            dt = _parse_iso_timestamp(rec.timestamp)
            if dt is None or dt < cutoff:
                continue
            # Defense-in-depth: re-verify every stored ref against current PrivacyGuard.
            safe_refs: list[str] = []
            hidden_count = rec.private_refs_count
            for ref in rec.refs:
                pub, is_priv = _classify_ref(config, guard, ref)
                if is_priv:
                    hidden_count += 1
                elif pub and pub not in safe_refs:
                    safe_refs.append(pub)

            safe_links: list[str] = []
            for raw_link in rec.links:
                try:
                    safe_links.append(validate_checkpoint_link(raw_link))
                except ValueError:
                    continue

            sanitized_summary, sec_hits = redact_secrets(rec.summary)
            sanitized_summary, inline_priv = _redact_inline_private_paths(config, sanitized_summary)
            hidden_count += inline_priv
            total_private_refs += hidden_count

            safe_rec = CheckpointRecord(
                event_id=rec.event_id,
                timestamp=rec.timestamp,
                harness=rec.harness,
                session=rec.session,
                summary=sanitized_summary,
                refs=tuple(safe_refs),
                links=tuple(safe_links),
                private_refs_count=hidden_count,
                redacted_secrets=rec.redacted_secrets + sec_hits,
            )
            recent_checkpoints.append(safe_rec)

        recent_checkpoints.sort(
            key=lambda r: _parse_iso_timestamp(r.timestamp) or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )

    handoff_cards: list[HandoffCard] = []
    handoff_exists = False
    handoff_path = config.handoff_file
    if handoff_path.is_file() and not guard.is_private_path(handoff_path) and not guard.is_hidden_path(handoff_path):
        handoff_text = guard.read_public_text(handoff_path)
        if handoff_text is not None:
            handoff_exists = True
            body = parse_frontmatter(handoff_text).body
            handoff_cards = parse_handoff_cards(body)

    open_tasks = summarize_open_tasks(config)

    return BriefReport(
        vault_root=str(config.vault_root.resolve()),
        vault_name=config.vault_name,
        days=days,
        generated_at=now_dt.isoformat(),
        checkpoints=tuple(recent_checkpoints),
        handoff_cards=tuple(handoff_cards),
        open_tasks=open_tasks,
        private_refs_count=total_private_refs,
        handoff_file_exists=handoff_exists,
        checkpoints_file_exists=checkpoints_exists,
    )


def format_checkpoint_result(result: CheckpointWriteResult) -> str:
    rec = result.record
    status = "duplicate (unchanged)" if result.duplicate else "recorded"
    parts = [
        f"Checkpoint {status}: {rec.event_id} ({rec.harness}"
        + (f" | {rec.session}" if rec.session else "")
        + f") -> {result.checkpoints_file}",
        f"  Summary: {rec.summary}",
    ]
    if result.daily_log_file:
        parts.append(f"  Daily log: {result.daily_log_file}")
    if rec.refs:
        parts.append(f"  Refs: {', '.join(rec.refs)}")
    if rec.links:
        parts.append(f"  Links: {', '.join(rec.links)}")
    if rec.private_refs_count:
        parts.append(f"  Private refs hidden: {rec.private_refs_count}")
    if rec.redacted_secrets:
        parts.append(f"  Secrets redacted: {rec.redacted_secrets}")
    return "\n".join(parts)


def format_brief_human(report: BriefReport) -> str:
    """Render a concise, human-friendly 'where did we leave off?' summary."""
    ot = report.open_tasks
    lines = [
        f"Metis Brief — {report.vault_name} (last {report.days} day(s))",
        f"Checkpoints: {len(report.checkpoints)} | Active handoff cards: {len(report.handoff_cards)}",
        f"Open tasks: {ot.get('active', 0)} active, {ot.get('blocked', 0)} blocked, {ot.get('waiting', 0)} waiting",
    ]
    if report.private_refs_count:
        lines.append(f"Private references hidden: {report.private_refs_count}")

    lines.append("")
    lines.append("## Active Session Handoffs")
    if not report.handoff_cards:
        lines.append("  (none)")
    else:
        for card in report.handoff_cards:
            lines.append(f"- [{card.timestamp} | {card.label} | {card.session_id}]")
            for body_line in card.body.splitlines():
                stripped = body_line.strip()
                if stripped:
                    lines.append(f"    {stripped}")

    lines.append("")
    lines.append(f"## Recent Checkpoints (last {report.days} day(s))")
    if not report.checkpoints:
        lines.append("  (none)")
    else:
        for rec in report.checkpoints:
            ts_short = rec.timestamp[:16].replace("T", " ")
            meta = f"{ts_short} | {rec.harness}" + (f" | {rec.session}" if rec.session else "")
            lines.append(f"- [{meta}] {rec.summary} ({rec.event_id})")
            if rec.refs:
                lines.append(f"    refs: {', '.join(rec.refs)}")
            if rec.links:
                lines.append(f"    links: {', '.join(rec.links)}")
            if rec.private_refs_count:
                lines.append(f"    private refs hidden: {rec.private_refs_count}")

    return "\n".join(lines)
