"""On-demand learning candidates ledger (`stream/learnings.jsonl`) for Metis.

Stores tentative learnings that are not yet ready to become permanent `wiki/`
notes, with strict secret/private redaction and zero external dependencies.

Design invariants:
- Pure Python 3 standard library only; cross-platform UTF-8 (`newline="\n"`).
- On-demand persistence: `<stream>/learnings.jsonl` is created only on first
  `add_learning` write; `list_learnings` is strictly read-only.
- Fail-closed privacy & secret redaction:
  - Redacts detected API keys, tokens, PEM blocks, credentials, and inline
    private vault paths from candidates, sources, scopes, and dismiss reasons.
  - Never stores private (`private/`, `privacy.exclude_paths`, `visibility: private`),
    hidden dot-paths, or vault-escaping paths in `source`.
- Atomic JSONL writes via `atomic_write_text`.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from metis._io import _is_link_or_junction, atomic_write_text, rel_posix
from metis.checkpoints import (
    _SAFE_TOKEN_RE,
    _classify_ref,
    _redact_inline_private_paths,
    redact_secrets,
    validate_checkpoint_link,
)
from metis.config import VaultConfig
from metis.privacy import PrivacyGuard

VALID_LEARNING_STATUSES = ("active", "dismissed")

_WHITESPACE_RE = re.compile(r"\s+")
_SCOPE_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._:/ -]+")


@dataclass(frozen=True)
class LearningRecord:
    """A single learning candidate stored in `<stream>/learnings.jsonl`."""

    id: str
    timestamp: str
    candidate: str
    source: str = ""
    scope: str = ""
    session: str = ""
    status: str = "active"
    dismissed_at: str = ""
    dismissed_reason: str = ""
    redacted_secrets: int = 0
    private_redacted: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "timestamp": self.timestamp,
            "candidate": self.candidate,
            "source": self.source,
            "scope": self.scope,
            "session": self.session,
            "status": self.status,
            "dismissed_at": self.dismissed_at,
            "dismissed_reason": self.dismissed_reason,
            "redacted_secrets": self.redacted_secrets,
            "private_redacted": self.private_redacted,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LearningRecord | None:
        if not isinstance(data, dict):
            return None
        rec_id = str(data.get("id") or "").strip()
        timestamp = str(data.get("timestamp") or "").strip()
        candidate = str(data.get("candidate") or "").strip()
        if not rec_id or not timestamp or not candidate:
            return None
        raw_status = str(data.get("status") or "active").strip().lower()
        status = raw_status if raw_status in VALID_LEARNING_STATUSES else "active"
        try:
            red_sec = max(0, int(data.get("redacted_secrets", 0)))
        except (TypeError, ValueError):
            red_sec = 0
        try:
            priv_red = max(0, int(data.get("private_redacted", 0)))
        except (TypeError, ValueError):
            priv_red = 0
        return cls(
            id=rec_id,
            timestamp=timestamp,
            candidate=candidate,
            source=str(data.get("source") or "").strip(),
            scope=str(data.get("scope") or "").strip(),
            session=str(data.get("session") or "").strip(),
            status=status,
            dismissed_at=str(data.get("dismissed_at") or "").strip(),
            dismissed_reason=str(data.get("dismissed_reason") or "").strip(),
            redacted_secrets=red_sec,
            private_redacted=priv_red,
        )


@dataclass(frozen=True)
class LearningWriteResult:
    """Result of adding or dismissing a learning candidate."""

    action: str  # "add" or "dismiss"
    record: LearningRecord
    learnings_file: str
    already_dismissed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "learnings_file": self.learnings_file,
            "already_dismissed": self.already_dismissed,
            "record": self.record.to_dict(),
        }


def _assert_learnings_file_public(config: VaultConfig, guard: PrivacyGuard) -> Path:
    path = config.learnings_file
    if guard.is_private_path(path) or guard.is_hidden_path(path):
        raise ValueError("Configured learnings file resolves inside a private or hidden path.")
    if path.exists() or _is_link_or_junction(path):
        if path.is_dir():
            raise ValueError(f"Learnings file path is a directory: {path}")
        if _is_link_or_junction(path) and not guard.is_within_vault(path):
            raise ValueError(f"Learnings file symlink escapes vault: {path}")
    return path


def _load_records(path: Path) -> list[LearningRecord]:
    if not path.is_file():
        return []
    records: list[LearningRecord] = []
    raw_text = path.read_text(encoding="utf-8-sig")
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        rec = LearningRecord.from_dict(parsed)
        if rec is not None:
            records.append(rec)
    return records


def _write_records(path: Path, records: list[LearningRecord]) -> None:
    payload = "\n".join(json.dumps(r.to_dict(), ensure_ascii=False) for r in records)
    if payload:
        payload += "\n"
    atomic_write_text(path, payload)


def _sanitize_text(config: VaultConfig, text: str) -> tuple[str, int, int]:
    """Return `(sanitized_single_line_text, secret_hits, private_path_hits)`."""
    if not text:
        return "", 0, 0
    # Redact before collapsing whitespace so multiline PEM blocks are always caught.
    red1, sec1 = redact_secrets(text)
    collapsed = _WHITESPACE_RE.sub(" ", red1.strip())
    red2, sec2 = redact_secrets(collapsed)
    red3, priv_hits = _redact_inline_private_paths(config, red2)
    return red3, sec1 + sec2, priv_hits


def _sanitize_source(
    config: VaultConfig,
    guard: PrivacyGuard,
    raw_source: str,
) -> tuple[str, int, int]:
    """Sanitize `--source` fail-closed against private/hidden/escaping paths and URL secrets."""
    if not raw_source or not raw_source.strip():
        return "", 0, 0
    cleaned = raw_source.strip()
    if "\x00" in cleaned or "\r" in cleaned or "\n" in cleaned:
        return "", 0, 1

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        valid_url = validate_checkpoint_link(cleaned)
        return valid_url, 0, 0

    # If it looks like a vault/filesystem path, classify strictly through `_classify_ref`.
    looks_like_path = (
        "/" in cleaned
        or "\\" in cleaned
        or cleaned.lower().endswith((".md", ".jsonl", ".txt", ".json", ".toml", ".py"))
        or cleaned.startswith(".")
        or ":" in cleaned
    )
    if looks_like_path:
        pub, is_priv = _classify_ref(config, guard, cleaned)
        if is_priv:
            return "", 0, 1
        if pub:
            return pub, 0, 0
        return "", 0, 1

    # Freeform non-path source label: check if it matches a private top-level folder or note, and redact secrets.
    pub, is_priv = _classify_ref(config, guard, cleaned)
    if is_priv:
        return "", 0, 1
    sanitized, sec_hits, priv_hits = _sanitize_text(config, cleaned)
    if priv_hits > 0:
        return "", sec_hits, priv_hits
    return sanitized, sec_hits, 0


def _sanitize_scope(config: VaultConfig, raw_scope: str) -> tuple[str, int, int]:
    if not raw_scope or not raw_scope.strip():
        return "", 0, 0
    sanitized, sec_hits, priv_hits = _sanitize_text(config, raw_scope)
    if priv_hits > 0 or sec_hits > 0:
        return "", sec_hits, priv_hits
    cleaned = _SCOPE_CLEAN_RE.sub("", sanitized).strip()
    return cleaned[:64], 0, 0


def _derive_learning_id(
    existing_ids: set[str],
    *,
    timestamp: str,
    candidate: str,
    scope: str,
    source: str,
) -> str:
    seed = f"{timestamp}\n{scope}\n{source}\n{candidate}"
    base = f"lrn-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:8]}"
    if base not in existing_ids:
        return base
    occ = 2
    while True:
        occ_seed = f"{seed}\n#{occ}"
        alt = f"lrn-{hashlib.sha256(occ_seed.encode('utf-8')).hexdigest()[:8]}"
        if alt not in existing_ids:
            return alt
        occ += 1


def add_learning(
    config: VaultConfig,
    *,
    candidate: str,
    source: str = "",
    scope: str = "",
    session: str = "",
    now: datetime | None = None,
) -> LearningWriteResult:
    """Append a learning candidate to `<stream>/learnings.jsonl` (created on demand)."""
    if not isinstance(candidate, str) or not candidate.strip():
        raise ValueError("Learning candidate must be a non-empty string.")
    if "\x00" in candidate:
        raise ValueError("Learning candidate contains invalid NUL characters.")

    guard = PrivacyGuard(config)
    learnings_path = _assert_learnings_file_public(config, guard)
    root = config.vault_root.resolve()
    learnings_rel = rel_posix(learnings_path, root)

    clean_cand, cand_sec, cand_priv = _sanitize_text(config, candidate)
    if not clean_cand:
        raise ValueError("Learning candidate must be a non-empty string.")

    clean_source, src_sec, src_priv = _sanitize_source(config, guard, source)
    clean_scope, scope_sec, scope_priv = _sanitize_scope(config, scope)
    clean_session = _SAFE_TOKEN_RE.sub("", (session or "").strip())[:64]

    iso_ts = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()

    existing = _load_records(learnings_path)
    existing_ids = {r.id for r in existing}
    rec_id = _derive_learning_id(
        existing_ids,
        timestamp=iso_ts,
        candidate=clean_cand,
        scope=clean_scope,
        source=clean_source,
    )

    record = LearningRecord(
        id=rec_id,
        timestamp=iso_ts,
        candidate=clean_cand,
        source=clean_source,
        scope=clean_scope,
        session=clean_session,
        status="active",
        dismissed_at="",
        dismissed_reason="",
        redacted_secrets=cand_sec + src_sec + scope_sec,
        private_redacted=cand_priv + src_priv + scope_priv,
    )

    _write_records(learnings_path, [*existing, record])
    return LearningWriteResult(
        action="add",
        record=record,
        learnings_file=learnings_rel,
        already_dismissed=False,
    )


def list_learnings(
    config: VaultConfig,
    *,
    scope: str | None = None,
    include_dismissed: bool = False,
) -> list[LearningRecord]:
    """Read-only listing of learning candidates from `<stream>/learnings.jsonl`."""
    guard = PrivacyGuard(config)
    learnings_path = _assert_learnings_file_public(config, guard)
    if not learnings_path.is_file():
        return []

    scope_filter = scope.strip().lower() if isinstance(scope, str) and scope.strip() else None
    results: list[LearningRecord] = []

    for rec in _load_records(learnings_path):
        if not include_dismissed and rec.status == "dismissed":
            continue
        if scope_filter is not None and rec.scope.lower() != scope_filter:
            continue

        # Defense-in-depth re-sanitization on read in case privacy config changed since write.
        safe_cand, cand_sec, cand_priv = _sanitize_text(config, rec.candidate)
        safe_source, src_sec, src_priv = _sanitize_source(config, guard, rec.source)
        safe_reason, rsn_sec, rsn_priv = _sanitize_text(config, rec.dismissed_reason)
        results.append(
            LearningRecord(
                id=rec.id,
                timestamp=rec.timestamp,
                candidate=safe_cand,
                source=safe_source,
                scope=rec.scope,
                session=rec.session,
                status=rec.status,
                dismissed_at=rec.dismissed_at,
                dismissed_reason=safe_reason,
                redacted_secrets=rec.redacted_secrets + cand_sec + src_sec + rsn_sec,
                private_redacted=rec.private_redacted + cand_priv + src_priv + rsn_priv,
            )
        )

    return results


def dismiss_learning(
    config: VaultConfig,
    learning_id: str,
    *,
    reason: str = "",
    now: datetime | None = None,
) -> LearningWriteResult:
    """Mark an active learning candidate as dismissed in `<stream>/learnings.jsonl`."""
    ident = str(learning_id or "").strip()
    if not ident:
        raise ValueError("Learning identifier must be a non-empty ID.")

    guard = PrivacyGuard(config)
    learnings_path = _assert_learnings_file_public(config, guard)
    if not learnings_path.is_file():
        raise FileNotFoundError(f"Learning candidate not found: {ident!r}")

    root = config.vault_root.resolve()
    learnings_rel = rel_posix(learnings_path, root)
    records = _load_records(learnings_path)

    target_idx: int | None = None
    for idx, rec in enumerate(records):
        if rec.id == ident:
            target_idx = idx
            break

    if target_idx is None:
        raise FileNotFoundError(f"Learning candidate not found: {ident!r}")

    existing = records[target_idx]
    if existing.status == "dismissed":
        return LearningWriteResult(
            action="dismiss",
            record=existing,
            learnings_file=learnings_rel,
            already_dismissed=True,
        )

    clean_reason, rsn_sec, rsn_priv = _sanitize_text(config, reason)
    iso_ts = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()

    updated = LearningRecord(
        id=existing.id,
        timestamp=existing.timestamp,
        candidate=existing.candidate,
        source=existing.source,
        scope=existing.scope,
        session=existing.session,
        status="dismissed",
        dismissed_at=iso_ts,
        dismissed_reason=clean_reason,
        redacted_secrets=existing.redacted_secrets + rsn_sec,
        private_redacted=existing.private_redacted + rsn_priv,
    )
    records[target_idx] = updated
    _write_records(learnings_path, records)

    return LearningWriteResult(
        action="dismiss",
        record=updated,
        learnings_file=learnings_rel,
        already_dismissed=False,
    )


def format_learning_action(result: LearningWriteResult) -> str:
    """Render a concise human-readable summary for `metis learn add|dismiss`."""
    rec = result.record
    if result.action == "add":
        scope_part = f" [scope: {rec.scope}]" if rec.scope else ""
        lines = [
            f"Added learning {rec.id}{scope_part} -> {result.learnings_file}",
            f"  Candidate: {rec.candidate}",
        ]
        if rec.source:
            lines.append(f"  Source: {rec.source}")
        if rec.session:
            lines.append(f"  Session: {rec.session}")
        if rec.redacted_secrets:
            lines.append(f"  Secrets redacted: {rec.redacted_secrets}")
        if rec.private_redacted:
            lines.append(f"  Private references redacted: {rec.private_redacted}")
        return "\n".join(lines)

    if result.already_dismissed:
        return f"Learning {rec.id} was already dismissed (no changes)."
    reason_note = f" (reason: {rec.dismissed_reason})" if rec.dismissed_reason else ""
    return f"Dismissed learning {rec.id}{reason_note} in {result.learnings_file}"


def format_learnings_list(
    records: list[LearningRecord],
    *,
    scope: str | None = None,
) -> str:
    """Render a readable list of learning candidates."""
    scope_label = f" (scope={scope})" if scope else ""
    if not records:
        return f"No learning candidates found{scope_label}."

    lines = [f"Learning candidates{scope_label}: {len(records)}"]
    for rec in records:
        scope_tag = f" [scope: {rec.scope}]" if rec.scope else ""
        status_tag = f" ({rec.status})" if rec.status != "active" else ""
        lines.append(f"- [{rec.id}]{status_tag}{scope_tag} {rec.candidate}")
        details: list[str] = [f"date={rec.timestamp[:10]}"]
        if rec.source:
            details.append(f"source={rec.source}")
        if rec.session:
            details.append(f"session={rec.session}")
        if rec.dismissed_at:
            details.append(f"dismissed_at={rec.dismissed_at[:10]}")
        if rec.dismissed_reason:
            details.append(f"reason={rec.dismissed_reason}")
        lines.append(f"    {' | '.join(details)}")
    return "\n".join(lines)
