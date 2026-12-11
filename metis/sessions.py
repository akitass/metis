"""Out-of-vault session ledger for crash / orphan session recovery notices (Python 3 stdlib).

Hooks record lightweight lifecycle facts per harness session in
`<runtime_state_dir>/session-ledger.json`:
- `SessionStart` / `PreInvocation` upsert `{session_id, adapter, started_at,
  last_seen_at, turns, closed, notified}` (re-opening a session that resumes).
- `Stop` (when it does not block) marks the session `closed`.
- `PreCompact` bumps a `compactions` counter (a compacted session is substantial).

On the next `SessionStart`, a *different* previous session that never closed, went
idle, did real work, and left neither a `mind/handoff.md` card nor a checkpoint
yields one `- Recovery notice:` header line, then is marked `notified` forever.

Design invariants:
- Runtime state only: the ledger never lives in the vault and stores no note content.
- Fail-open: unreadable/unwritable runtime dirs (sandboxes) are silently skipped.
- Privacy: evidence lookups read only public `mind/handoff.md` / `checkpoints.jsonl`
  through `PrivacyGuard`; the edit scan inspects public note mtimes only.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from metis._io import atomic_write_text
from metis.checkpoints import _parse_iso_timestamp, list_checkpoint_sessions
from metis.config import VaultConfig
from metis.handoff import parse_handoff_cards
from metis.privacy import PrivacyGuard

SESSION_LEDGER_FILENAME = "session-ledger.json"
MAX_LEDGER_SESSIONS = 64
ORPHAN_IDLE_MINUTES = 10
ORPHAN_MIN_TURNS = 2
SESSION_EVENTS: tuple[str, ...] = ("start", "turn", "compact", "stop")

_LEDGER_VERSION = 1
_SESSION_ID_RE = re.compile(r"[^a-zA-Z0-9._:-]+")
_HANDOFF_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_LABEL_RE = re.compile(r"[^a-zA-Z0-9._-]+")


@dataclass(frozen=True)
class OrphanSession:
    """A previous session that ended without a handoff card or checkpoint."""

    session_id: str
    adapter: str
    started_at: str
    last_seen_at: str
    turns: int

    @property
    def short_id(self) -> str:
        return self.session_id[:8]

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "adapter": self.adapter,
            "started_at": self.started_at,
            "last_seen_at": self.last_seen_at,
            "turns": self.turns,
        }


def sanitize_session_id(raw: Any) -> str:
    """Return a ledger-safe session identifier (`[A-Za-z0-9._:-]`, max 64 chars)."""
    if not isinstance(raw, str):
        return ""
    return _SESSION_ID_RE.sub("", raw.strip())[:64]


def handoff_short_id(session_id: str) -> str:
    """Return the `<session_id[:8]>` form used in `mind/handoff.md` card headings."""
    return _HANDOFF_ID_RE.sub("", session_id or "")[:8]


def get_session_ledger_path(config: VaultConfig) -> Path:
    """Return the out-of-vault session ledger path."""
    return config.runtime_state_dir / SESSION_LEDGER_FILENAME


def _to_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return _to_utc(dt).isoformat(timespec="seconds")


def _parse_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    parsed = _parse_iso_timestamp(raw.strip())
    return _to_utc(parsed) if parsed is not None else None


def _as_int(raw: Any) -> int:
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def load_session_ledger(config: VaultConfig) -> dict[str, dict[str, Any]]:
    """Read the ledger as `{session_id: entry}` (empty on any read/parse error)."""
    path = get_session_ledger_path(config)
    try:
        if not path.is_file():
            return {}
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}
    raw_sessions = parsed.get("sessions") if isinstance(parsed, dict) else None
    if not isinstance(raw_sessions, dict):
        return {}
    sessions: dict[str, dict[str, Any]] = {}
    for raw_sid, entry in raw_sessions.items():
        sid = sanitize_session_id(raw_sid)
        if sid and isinstance(entry, dict):
            sessions[sid] = dict(entry)
    return sessions


def save_session_ledger(config: VaultConfig, sessions: dict[str, dict[str, Any]]) -> bool:
    """Atomically persist the newest `MAX_LEDGER_SESSIONS` entries; `False` if not writable."""
    ordered = sorted(
        sessions.items(),
        key=lambda kv: (_parse_ts(kv[1].get("last_seen_at")) or datetime.min.replace(tzinfo=timezone.utc)),
    )
    kept = dict(ordered[-MAX_LEDGER_SESSIONS:])
    payload = {"version": _LEDGER_VERSION, "sessions": kept}
    try:
        atomic_write_text(
            get_session_ledger_path(config),
            json.dumps(payload, indent=2, ensure_ascii=True) + "\n",
        )
    except OSError:
        # Fail-open: sandboxed or read-only runtime dirs must never break hooks.
        return False
    return True


def _upsert_entry(
    sessions: dict[str, dict[str, Any]],
    session_id: str,
    *,
    adapter: str,
    now_iso: str,
    transcript_path: str = "",
) -> dict[str, Any]:
    existing = sessions.get(session_id)
    entry: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {
        "session_id": session_id,
        "adapter": "",
        "started_at": now_iso,
        "last_seen_at": now_iso,
        "turns": 0,
        "closed": False,
        "notified": False,
    }
    clean_adapter = _LABEL_RE.sub("", adapter or "")[:32]
    if clean_adapter:
        entry["adapter"] = clean_adapter
    entry["session_id"] = session_id
    entry["last_seen_at"] = now_iso
    entry["turns"] = _as_int(entry.get("turns"))
    entry["closed"] = bool(entry.get("closed"))
    entry["notified"] = bool(entry.get("notified"))
    if transcript_path and transcript_path.strip():
        entry["transcript_path"] = transcript_path.strip()
    # Activity re-arms evaluation of a session previously judged trivial.
    entry.pop("reviewed", None)
    sessions[session_id] = entry
    return entry


def record_session_event(
    config: VaultConfig,
    session_id: str,
    *,
    adapter: str,
    event: str,
    now: datetime | None = None,
    transcript_path: str = "",
) -> dict[str, Any] | None:
    """Record a lifecycle event (`start`, `turn`, `compact`, `stop`) for `session_id`.

    Returns the updated ledger entry, or `None` when the session id is empty or a
    `stop` arrives for a session the ledger never saw.
    """
    if event not in SESSION_EVENTS:
        raise ValueError(f"Unsupported session ledger event: {event!r}")
    sid = sanitize_session_id(session_id)
    if not sid:
        return None
    now_iso = _iso(now if now is not None else datetime.now(timezone.utc))
    sessions = load_session_ledger(config)

    if event == "stop":
        existing = sessions.get(sid)
        if not isinstance(existing, dict):
            return None
        entry = dict(existing)
        entry["closed"] = True
        entry["last_seen_at"] = now_iso
        sessions[sid] = entry
    else:
        entry = _upsert_entry(
            sessions, sid, adapter=adapter, now_iso=now_iso, transcript_path=transcript_path
        )
        entry["closed"] = False
        if event == "turn":
            entry["turns"] = _as_int(entry.get("turns")) + 1
        elif event == "compact":
            entry["compactions"] = _as_int(entry.get("compactions")) + 1

    save_session_ledger(config, sessions)
    return entry


def _last_activity(entry: dict[str, Any]) -> datetime | None:
    """Return the newest of `last_seen_at` and the harness transcript mtime (live-session guard)."""
    latest = _parse_ts(entry.get("last_seen_at"))
    raw_transcript = entry.get("transcript_path")
    if isinstance(raw_transcript, str) and raw_transcript.strip():
        try:
            mtime = datetime.fromtimestamp(Path(raw_transcript).expanduser().stat().st_mtime, tz=timezone.utc)
        except (OSError, ValueError, OverflowError):
            mtime = None
        if mtime is not None and (latest is None or mtime > latest):
            latest = mtime
    return latest


def _public_handoff_ids(config: VaultConfig, guard: PrivacyGuard) -> set[str]:
    path = config.handoff_file
    try:
        if not path.is_file():
            return set()
        text = guard.read_public_text(path)
    except OSError:
        return set()
    if text is None:
        return set()
    return {card.session_id.lower() for card in parse_handoff_cards(text) if card.session_id}


def _public_note_mtimes(config: VaultConfig, guard: PrivacyGuard) -> list[datetime]:
    """Modification times of public vault notes, excluding `stream/` traces."""
    stream_dir = config.stream_dir.resolve()
    mtimes: list[datetime] = []
    for md_path in guard.iter_public_markdown():
        try:
            md_path.resolve().relative_to(stream_dir)
            continue
        except (OSError, ValueError):
            pass
        try:
            mtimes.append(datetime.fromtimestamp(md_path.stat().st_mtime, tz=timezone.utc))
        except (OSError, ValueError, OverflowError):
            continue
    return mtimes


def find_orphan_sessions(
    config: VaultConfig,
    sessions: dict[str, dict[str, Any]],
    *,
    current_session_id: str = "",
    now: datetime | None = None,
    idle_minutes: int = ORPHAN_IDLE_MINUTES,
    min_turns: int = ORPHAN_MIN_TURNS,
    guard: PrivacyGuard | None = None,
) -> list[OrphanSession]:
    """Return unclosed, un-notified, idle, substantial previous sessions (newest first).

    Mutates `sessions` in place: entries with a matching handoff card or checkpoint are
    marked `closed`; idle sessions without real work are marked `reviewed` so the
    vault edit scan never repeats for them.
    """
    current = sanitize_session_id(current_session_id)
    ref_now = _to_utc(now if now is not None else datetime.now(timezone.utc))
    idle_cutoff = timedelta(minutes=max(0, idle_minutes))

    idle: list[tuple[str, dict[str, Any], datetime]] = []
    for sid, entry in sessions.items():
        if sid == current or entry.get("closed") or entry.get("notified") or entry.get("reviewed"):
            continue
        last = _last_activity(entry)
        if last is None or ref_now - last < idle_cutoff:
            continue
        idle.append((sid, entry, last))
    if not idle:
        return []

    active_guard = guard if guard is not None else PrivacyGuard(config)
    handoff_ids = _public_handoff_ids(config, active_guard)
    try:
        checkpoint_sessions = list_checkpoint_sessions(config, guard=active_guard)
    except (OSError, ValueError):
        checkpoint_sessions = set()

    note_mtimes: list[datetime] | None = None
    orphans: list[tuple[datetime, OrphanSession]] = []
    for sid, entry, last in idle:
        sid_lower = sid.lower()
        short = handoff_short_id(sid).lower()
        if (short and short in handoff_ids) or sid_lower in checkpoint_sessions or (
            len(sid_lower) >= 8 and sid_lower[:8] in checkpoint_sessions
        ):
            entry["closed"] = True
            continue

        turns = _as_int(entry.get("turns"))
        substantial = (
            turns >= min_turns
            or _as_int(entry.get("compactions")) > 0
            or bool(entry.get("vault_edits"))
        )
        if not substantial:
            started = _parse_ts(entry.get("started_at"))
            if started is not None:
                if note_mtimes is None:
                    note_mtimes = _public_note_mtimes(config, active_guard)
                window_end = last + idle_cutoff
                if any(started <= m <= window_end for m in note_mtimes):
                    entry["vault_edits"] = True
                    substantial = True
        if not substantial:
            entry["reviewed"] = True
            continue

        orphans.append(
            (
                last,
                OrphanSession(
                    session_id=sid,
                    adapter=str(entry.get("adapter") or "unknown"),
                    started_at=str(entry.get("started_at") or ""),
                    last_seen_at=str(entry.get("last_seen_at") or ""),
                    turns=turns,
                ),
            )
        )

    orphans.sort(key=lambda item: item[0], reverse=True)
    return [orphan for _, orphan in orphans]


def format_recovery_notice(orphans: list[OrphanSession]) -> str:
    """Render the single `- Recovery notice:` `SessionStart` header line."""
    if not orphans:
        return ""
    first = orphans[0]
    adapter = _LABEL_RE.sub("", first.adapter)[:32] or "unknown"
    line = (
        f"- Recovery notice: Previous session {first.short_id} ({adapter}) "
        "ended without a handoff card or checkpoint."
    )
    if len(orphans) > 1:
        line += f" (+{len(orphans) - 1} more)"
    return line


def session_start_recovery(
    config: VaultConfig,
    *,
    session_id: str = "",
    adapter: str = "",
    now: datetime | None = None,
    transcript_path: str = "",
    idle_minutes: int = ORPHAN_IDLE_MINUTES,
) -> str:
    """Detect orphaned previous sessions, mark them notified, and register the current session.

    Returns the one-time recovery notice line, or `""`.
    """
    ref_now = now if now is not None else datetime.now(timezone.utc)
    sessions = load_session_ledger(config)
    sid = sanitize_session_id(session_id)
    orphans = find_orphan_sessions(
        config,
        sessions,
        current_session_id=sid,
        now=ref_now,
        idle_minutes=idle_minutes,
    )
    for orphan in orphans:
        sessions[orphan.session_id]["notified"] = True
    if sid:
        entry = _upsert_entry(
            sessions, sid, adapter=adapter, now_iso=_iso(ref_now), transcript_path=transcript_path
        )
        entry["closed"] = False
    if sessions:
        save_session_ledger(config, sessions)
    return format_recovery_notice(orphans)


__all__ = [
    "MAX_LEDGER_SESSIONS",
    "ORPHAN_IDLE_MINUTES",
    "ORPHAN_MIN_TURNS",
    "OrphanSession",
    "SESSION_LEDGER_FILENAME",
    "find_orphan_sessions",
    "format_recovery_notice",
    "get_session_ledger_path",
    "handoff_short_id",
    "load_session_ledger",
    "record_session_event",
    "sanitize_session_id",
    "save_session_ledger",
    "session_start_recovery",
]
