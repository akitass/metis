"""Source-linked `metis checkpoint` and `metis brief` engine (v0.4.0).

Design invariants:
- Pure Python 3 standard library only.
- Zero new top-level vault folders: stores structured JSONL records on-demand at
  `<stream>/checkpoints.jsonl` (created only on first write).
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
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import urlparse

from metis._io import atomic_write_text, rel_posix
from metis.config import VaultConfig
from metis.frontmatter import parse_frontmatter
from metis.handoff import HandoffCard, parse_handoff_cards
from metis.privacy import PrivacyGuard
from metis.tasks import summarize_open_tasks

DEFAULT_BRIEF_DAYS = 7
DEFAULT_HARNESS_NAME = "manual"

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

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoints_file": self.checkpoints_file,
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


def _redact_inline_private_paths(config: VaultConfig, text: str) -> tuple[str, int]:
    """Redact mentions of configured private vault folders or excluded files in free-form text."""
    root = config.vault_root.resolve()
    prefixes: list[str] = []
    for priv in config.private_paths:
        try:
            rel = priv.resolve().relative_to(root).as_posix().strip("/")
        except (OSError, ValueError):
            continue
        if rel and rel not in prefixes:
            prefixes.append(rel)

    if not prefixes:
        return text, 0

    count = 0
    out = text
    for prefix in sorted(prefixes, key=len, reverse=True):
        # Match either `<prefix>/<subpath>` or exact single-file exclusions like `03-areas/secret.md`.
        if "/" in prefix or prefix.lower().endswith(".md"):
            pattern = re.compile(
                rf"(?<![A-Za-z0-9_.-])(?:\.?[\\/])?{re.escape(prefix)}(?:[\\/][^\s\"'`)\],;]+)*(?=$|[\s\"'`)\],;])",
                re.IGNORECASE,
            )
        else:
            pattern = re.compile(
                rf"(?<![A-Za-z0-9_.-])(?:\.?[\\/])?{re.escape(prefix)}(?:[\\/][^\s\"'`)\],;]+)+",
                re.IGNORECASE,
            )

        def _repl(_m: re.Match[str]) -> str:
            nonlocal count
            count += 1
            return "[REDACTED_PRIVATE_PATH]"

        out = pattern.sub(_repl, out)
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
            return None, False
        if guard.is_private_file(target):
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
    return dt


def _assert_checkpoints_file_public(config: VaultConfig, guard: PrivacyGuard) -> Path:
    path = config.checkpoints_file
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
) -> CheckpointWriteResult:
    """Record a source-linked checkpoint into `<stream>/checkpoints.jsonl` (idempotent by `event_id`)."""
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("Checkpoint summary must be a non-empty string.")

    guard = PrivacyGuard(config)
    checkpoints_path = _assert_checkpoints_file_public(config, guard)
    root = config.vault_root.resolve()
    checkpoints_rel = rel_posix(checkpoints_path, root)

    clean_harness = _SAFE_TOKEN_RE.sub("", (harness or DEFAULT_HARNESS_NAME).strip().lower()) or DEFAULT_HARNESS_NAME
    clean_session = _SAFE_TOKEN_RE.sub("", (session or "").strip())[:64]

    # Redact secrets and inline private paths in summary.
    clean_summary_raw = _WHITESPACE_RE.sub(" ", summary.strip())
    redacted_summary, secret_hits = redact_secrets(clean_summary_raw)
    redacted_summary, inline_priv_hits = _redact_inline_private_paths(config, redacted_summary)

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

    existing_records = _load_existing_checkpoints(checkpoints_path)
    for existing in existing_records:
        if existing.event_id == resolved_event_id:
            return CheckpointWriteResult(
                record=existing,
                checkpoints_file=checkpoints_rel,
                created=False,
                duplicate=True,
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

    return CheckpointWriteResult(
        record=record,
        checkpoints_file=checkpoints_rel,
        created=True,
        duplicate=False,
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

    checkpoints_path = _assert_checkpoints_file_public(config, guard)
    checkpoints_exists = checkpoints_path.is_file()
    recent_checkpoints: list[CheckpointRecord] = []
    total_private_refs = 0

    if checkpoints_exists:
        for rec in _load_existing_checkpoints(checkpoints_path):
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
