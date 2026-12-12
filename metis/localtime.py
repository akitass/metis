"""Local calendar date/time for human-readable daily `stream/YYYY-MM-DD.md` files.

Machine-readable timestamps (JSONL ledgers, runtime state) stay in UTC. Only the daily
Markdown file name, its heading date, and its displayed times follow the user's timezone:
`[vault] timezone` (IANA name) when set and resolvable, else the system local timezone.
"""

from __future__ import annotations

from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo

from metis.config import VaultConfig

_UTC_NAMES = frozenset({"utc", "etc/utc", "z"})


def resolve_timezone(config: VaultConfig) -> tzinfo | None:
    """Return the configured timezone, or `None` to use the system local timezone.

    An unknown name, or a missing IANA database (Windows without `tzdata`), falls back to
    `None` instead of failing a checkpoint write.
    """
    name = config.timezone.strip()
    if not name:
        return None
    if name.lower() in _UTC_NAMES:
        return timezone.utc  # Works without an IANA database.
    try:
        return ZoneInfo(name)
    except (OSError, ValueError, LookupError):  # ZoneInfoNotFoundError is a LookupError.
        return None


def to_local(config: VaultConfig, moment: datetime | None = None) -> datetime:
    """Convert `moment` (default: now; naive values are UTC) to the vault's display timezone."""
    if moment is None:
        moment = datetime.now(timezone.utc)
    elif moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return moment.astimezone(resolve_timezone(config))
    except (OSError, OverflowError, ValueError):
        # Dates outside the platform's supported local-time range.
        return moment.astimezone(timezone.utc)


def local_day(config: VaultConfig, moment: datetime | None = None) -> str:
    """Local calendar date (`YYYY-MM-DD`) used for daily stream file names and headings."""
    return to_local(config, moment).strftime("%Y-%m-%d")


def format_local_time(local: datetime) -> str:
    """Render `HH:MM UTC[+HH:MM]` so a local display time stays unambiguous across devices."""
    raw = local.strftime("%z")  # "+0300"; `%Z` is a long localized name on Windows.
    offset = "" if raw[:5] in ("", "+0000", "-0000") else f"{raw[:3]}:{raw[3:5]}"
    return f"{local.strftime('%H:%M')} UTC{offset}"
