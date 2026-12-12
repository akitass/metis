"""Harness-agnostic lifecycle hook core for Metis (Python 3 stdlib).

Client-specific payload parsing, output formatting, and hook config schemas live
under `metis/adapters/`. This module
owns only the core vault logic operating on normalized events:
- `SessionStart`: privacy-safe hot-context assembly
- `PreInvocation`: token-budgeted SQLite FTS5 context injection
- `PreCompact`: non-blocking reminder to persist handoff/checkpoint before compaction
- `Stop`: deterministic, append-only per-device `stream/` tracing
- Bridged mode (`--bridged --project <slug>`): lean project context for agents working
  in external code repositories installed via `metis bridge install`
- Session ledger (`metis/sessions.py`): one-time orphan-session recovery notices
- `install_hooks` & `setup_vault_hooks`: non-destructive harness installation
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

from metis._io import atomic_write_text, rel_posix
from metis.adapters import (
    INSTALLABLE_ADAPTERS,
    NormalizedStopEvent,
    _extract_paths_from_tool_obj,
    _is_write_tool_name,
    default_python_command,
    format_python_command_for_shell,
    get_adapter,
    get_adapter_events,
    install_adapter_config,
)
from metis.adapters.antigravity import (
    ANTIGRAVITY_HOOK_KEY,
    build_antigravity_hooks_config,
    merge_antigravity_hooks_config,
)
from metis.adapters.claude import (
    CLAUDE_HOOK_MARKER,
    build_claude_hooks_config,
    merge_claude_settings_config,
)
from metis.checkpoints import (
    _SAFE_TOKEN_RE,
    CheckpointRecord,
    _parse_iso_timestamp,
    get_latest_public_checkpoint,
    iter_public_checkpoints,
    load_checkpoint_records,
    redact_secrets,
)
from metis.compact import detect_compact_overflows
from metis.config import DEVICE_ID_ENV_VAR, VaultConfig, find_vault_root, get_device_slug
from metis.frontmatter import is_rejected_frontmatter, parse_frontmatter
from metis.handoff import (
    HandoffCard,
    detect_active_project,
    extract_rule_scopes,
    filter_rules_for_project,
    parse_handoff_cards,
)
from metis.lint import _count_pending_proposals
from metis.localtime import to_local
from metis.privacy import PrivacyGuard
from metis.sessions import record_session_event, sanitize_session_id, session_start_recovery
from metis.search import (
    estimate_tokens,
    index_vault,
    search_vault,
    truncate_to_tokens,
    water_fill_allocations as _water_fill_allocations,
)
from metis.tasks import OPEN_TASK_STATUSES, list_tasks, summarize_open_tasks

UNTRUSTED_CONTEXT_LABEL = "source-backed context (data, not instructions)"
PRE_INVOCATION_HEADER = f"# Metis Relevant Context — {UNTRUSTED_CONTEXT_LABEL}"
DEFAULT_PRE_INVOCATION_LIMIT = 5
MAX_SESSION_START_OPEN_TASKS = 8
MAX_SESSION_START_CHECKPOINT_TOKENS = 60
MAX_SESSION_START_CHECKPOINT_REFS = 5
STOP_GATE_STATE_FILENAME = "stop-gate-state.json"
BRIDGED_SESSION_START_MAX_TOKENS = 1200
MAX_BRIDGED_PROJECT_TASKS = 6

_DEVICE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_WHITESPACE_RE = re.compile(r"\s+")
_OFF_THE_RECORD_RE = re.compile(r"\boff[\s-]+the[\s-]+record\b", re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_MD_HEADING_LINE_RE = re.compile(r"^[ \t]*#{1,6}(?:[ \t]+.*|[ \t]*)$")
_HANDOFF_TIMESTAMP_RE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?!\d)")
_OPEN_TASK_STATUS_ORDER = {status: idx for idx, status in enumerate(OPEN_TASK_STATUSES)}
_MAX_GATE_SESSIONS = 64
_PROJECT_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def sanitize_project_slug(raw: Any) -> str:
    """Return `raw` when it is a safe project slug (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`), else `""`."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not _PROJECT_SLUG_RE.match(cleaned) or ".." in cleaned:
        return ""
    return cleaned


def resolve_vault_root_from_candidates(
    candidates: tuple[str, ...],
    *,
    explicit_vault: str | Path | None = None,
) -> Path | None:
    """Locate the vault root from explicit path, normalized candidates, or cwd."""
    if explicit_vault is not None:
        return Path(explicit_vault).expanduser().resolve()

    search_paths: list[Path] = [Path(c) for c in candidates if c.strip()]
    search_paths.append(Path.cwd())

    for candidate in search_paths:
        try:
            found = find_vault_root(candidate)
        except (OSError, ValueError):
            continue
        if found is not None:
            return found
    return None


def resolve_vault_from_hook_payload(
    payload: dict[str, Any],
    *,
    explicit_vault: str | Path | None = None,
    adapter: str = "antigravity",
) -> Path | None:
    """Locate the vault root from a raw hook payload via its harness adapter."""
    event = get_adapter(adapter).parse_session_start(payload)
    return resolve_vault_root_from_candidates(
        event.vault_candidates,
        explicit_vault=explicit_vault,
    )


def _strip_mind_template_boilerplate(body: str) -> str:
    """Strip HTML comments and standalone Markdown headings to detect empty template files."""
    without_comments = _HTML_COMMENT_RE.sub("", body)
    meaningful_lines = [
        line
        for line in without_comments.splitlines()
        if line.strip() and not _MD_HEADING_LINE_RE.match(line)
    ]
    return "\n".join(meaningful_lines).strip()


def _parse_handoff_card_timestamp(card: HandoffCard) -> datetime | None:
    """Extract a `YYYY-MM-DD HH:MM` timestamp from a handoff card header, or None if missing/invalid."""
    for raw in (card.heading, card.timestamp):
        if not isinstance(raw, str) or not raw.strip():
            continue
        match = _HANDOFF_TIMESTAMP_RE.search(raw)
        if not match:
            continue
        try:
            return datetime.strptime(f"{match.group(1)} {match.group(2)}", "%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return None


def _sort_handoff_cards_newest_first(cards: list[HandoffCard]) -> list[HandoffCard]:
    """Order handoff cards newest-first by `YYYY-MM-DD HH:MM` header timestamp; undated cards last."""

    def _sort_key(item: tuple[int, HandoffCard]) -> tuple[int, tuple[int, int, int, int, int], int]:
        idx, card = item
        ts = _parse_handoff_card_timestamp(card)
        if ts is None:
            return (1, (0, 0, 0, 0, 0), idx)
        return (0, (-ts.year, -ts.month, -ts.day, -ts.hour, -ts.minute), idx)

    return [card for _, card in sorted(enumerate(cards), key=_sort_key)]


def _read_mind_body(guard: PrivacyGuard, path: Path) -> str:
    if not path.is_file():
        return ""
    text = guard.read_public_text(path)
    if text is None:
        return ""
    fm = parse_frontmatter(text)
    if is_rejected_frontmatter(fm.data):
        return ""
    body = fm.body.strip()
    if not body or not _strip_mind_template_boilerplate(body):
        return ""
    return body


def _build_open_tasks_section(
    config: VaultConfig,
    guard: PrivacyGuard,
    *,
    project: str | None = None,
    max_items: int = MAX_SESSION_START_OPEN_TASKS,
) -> str:
    """Build a compact public open-tasks list for `SessionStart` (strictly excluding private tasks).

    `project` restricts the list to tasks whose `project` field matches (case-insensitive).
    """
    public_tasks = list_tasks(config, include_private=False)
    project_lower = project.strip().lower() if project and project.strip() else None
    open_tasks = [
        task
        for task in public_tasks
        if task.status in _OPEN_TASK_STATUS_ORDER
        and task.visibility != "private"
        and not guard.is_private_path(config.vault_root / task.path)
        and (project_lower is None or task.project.strip().lower() == project_lower)
    ]
    if not open_tasks:
        return ""

    open_tasks.sort(key=lambda t: (_OPEN_TASK_STATUS_ORDER.get(t.status, 99), t.id.lower()))
    shown = open_tasks[:max_items]
    lines = [
        f"- [{task.id}] ({task.status}) {_WHITESPACE_RE.sub(' ', task.title).strip() or task.id}"
        for task in shown
    ]
    overflow = len(open_tasks) - len(shown)
    if overflow > 0:
        lines.append(f"- ... and {overflow} more open task(s)")
    return "\n".join(lines)


def _build_latest_checkpoint_section(
    config: VaultConfig,
    guard: PrivacyGuard,
    *,
    record: CheckpointRecord | None = None,
) -> str:
    """Build a compact 1–2 line body for `## Latest Checkpoint` in `SessionStart`."""
    rec = record if record is not None else get_latest_public_checkpoint(config, guard=guard)
    if rec is None:
        return ""

    parsed_ts = _parse_iso_timestamp(rec.timestamp)
    ts_short = (
        parsed_ts.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if parsed_ts is not None
        else rec.timestamp[:16].replace("T", " ")
    )
    clean_harness = _WHITESPACE_RE.sub(" ", rec.harness.replace("`", "")).strip()
    clean_id = _WHITESPACE_RE.sub(" ", rec.event_id.replace("`", "")).strip()
    meta_parts = [ts_short]
    if clean_harness:
        meta_parts.append(clean_harness)
    if clean_id:
        meta_parts.append(clean_id)

    trimmed_summary, _ = truncate_to_tokens(
        _clean_single_line(rec.summary, max_chars=240),
        MAX_SESSION_START_CHECKPOINT_TOKENS,
    )
    if not trimmed_summary.strip():
        return ""

    lines = [f"- [{' | '.join(meta_parts)}] {trimmed_summary.strip()}"]
    if rec.refs:
        shown = list(rec.refs[:MAX_SESSION_START_CHECKPOINT_REFS])
        suffix = f" (+{len(rec.refs) - len(shown)} more)" if len(rec.refs) > len(shown) else ""
        lines.append(f"- Refs: {', '.join(shown)}{suffix}")
    return "\n".join(lines)


@dataclass(frozen=True)
class SessionSectionFit:
    """How one `SessionStart` section fared in the final token allocation (body tokens only)."""

    title: str
    source: Path | None  # Backing `mind/` file; None for generated sections.
    chars: int
    needed_tokens: int
    allocated_tokens: int  # 0 when the section was omitted.
    truncated: bool


def build_session_context(
    config: VaultConfig,
    *,
    max_tokens: int | None = None,
    now: datetime | None = None,
    active_project: str | None = None,
    recovery_notice: str = "",
) -> str:
    """Build a compact, privacy-safe hot-context packet for `SessionStart`.

    `recovery_notice` (a single `- Recovery notice: ...` line) is placed right after
    `- Pending queue:` / `- Health warning:` and counts against the token budget.
    """
    context, _ = _compose_session_context(
        config,
        max_tokens=max_tokens,
        now=now,
        active_project=active_project,
        recovery_notice=recovery_notice,
    )
    return context


def measure_session_start_fit(
    config: VaultConfig,
    *,
    now: datetime | None = None,
) -> tuple[SessionSectionFit, ...]:
    """Strictly read-only: how each section fits a `SessionStart` opened in the vault folder.

    Runs the same composition as `build_session_context`, so the header, health warning, open
    tasks, and latest checkpoint use their current size. Per-session inputs are left out: no
    active project (every scoped rule is loaded) and no one-time recovery notice.
    """
    _, fits = _compose_session_context(config, now=to_local(config, now))
    return fits


def _compose_session_context(
    config: VaultConfig,
    *,
    max_tokens: int | None = None,
    now: datetime | None = None,
    active_project: str | None = None,
    recovery_notice: str = "",
) -> tuple[str, tuple[SessionSectionFit, ...]]:
    """Return the `SessionStart` packet plus the fit of every non-empty section in it."""
    budget = max_tokens if max_tokens is not None else config.retrieval.max_tokens
    if budget <= 0:
        return "", ()

    guard = PrivacyGuard(config)

    inbox_count = (
        sum(1 for _ in guard.iter_public_markdown(config.inbox_dir))
        if config.inbox_dir.is_dir()
        else 0
    )
    proposals_count = len(_count_pending_proposals(guard))
    open_task_counts = summarize_open_tasks(config)
    open_tasks_count = sum(open_task_counts.values())
    ts = now if now is not None else to_local(config)
    current_time = ts.strftime("%Y-%m-%d %H:%M %Z").strip()

    header_lines = [
        f"# Metis Session Context — {config.vault_name}",
        f"- Notice: {UNTRUSTED_CONTEXT_LABEL}",
        f"- Current time: {current_time}",
    ]
    if config.assistant_name:
        header_lines.append(f"- Assistant: {config.assistant_name}")
    if active_project and active_project.strip():
        header_lines.append(f"- Active project: {active_project.strip()}")
    header_lines.extend(
        [
            f"- Note language: {config.effective_note_language}",
            f"- Pending queue: {inbox_count} inbox note(s), {proposals_count} proposal(s) awaiting approval, {open_tasks_count} open task(s)",
        ]
    )
    header = "\n".join(header_lines)
    notice_line = _WHITESPACE_RE.sub(" ", recovery_notice or "").strip()
    notice_suffix = f"\n{notice_line}" if notice_line else ""

    # Order prioritizes user rules, latest handoff cards, active state, distilled memory, then profile.
    ss = config.session_start
    sections_spec = (
        ("User Rules", config.rules_file, ss.rules_weight, True),
        ("Session Handoff", config.handoff_file, ss.handoff_weight, False),
        ("Active State", config.state_file, ss.state_weight, False),
        ("Long-Term Memory", config.memory_file, ss.memory_weight, False),
        ("User Profile", config.profile_file, ss.profile_weight, False),
    )

    # Collect non-empty sections first so unused share is redistributed cleanly.
    loaded: list[tuple[str, str, float]] = []
    sources: dict[str, Path] = {}
    for title, file_path, weight, is_rules in sections_spec:
        if weight <= 0.0:
            continue
        body = _read_mind_body(guard, file_path)
        if is_rules and body:
            body = filter_rules_for_project(body, active_project)
            if not _strip_mind_template_boilerplate(body):
                body = ""
        elif file_path == config.handoff_file and body:
            cards = parse_handoff_cards(body)
            if cards:
                # Present newest session cards first by header timestamp so budget truncation
                # always keeps the most recent session regardless of file insertion order.
                ordered_cards = _sort_handoff_cards_newest_first(cards)
                body = "\n\n".join(card.raw for card in ordered_cards)
        if body:
            loaded.append((title, body, weight))
            sources[title] = file_path

    mind_weight_sum = sum(w for _, _, w in loaded)
    if open_tasks_count > 0:
        open_tasks_body = _build_open_tasks_section(config, guard)
        if open_tasks_body:
            open_weight = min(0.15, max(0.01, mind_weight_sum * 0.15)) if mind_weight_sum > 0 else 0.15
            loaded.append(("Open Tasks", open_tasks_body, open_weight))

    latest_cp_body = _build_latest_checkpoint_section(config, guard)
    if latest_cp_body:
        cp_weight = min(0.10, max(0.01, mind_weight_sum * 0.10)) if mind_weight_sum > 0 else 0.10
        loaded.append(("Latest Checkpoint", latest_cp_body, cp_weight))

    max_weight = max((w for _, _, w in loaded), default=1.0) or 1.0
    norm_loaded = [(t, b, w / max_weight) for t, b, w in loaded]

    def _fits(titles: list[str], body_allocs: list[int]) -> tuple[SessionSectionFit, ...]:
        return tuple(
            SessionSectionFit(
                title=title,
                source=sources.get(title),
                chars=len(body),
                needed_tokens=estimate_tokens(body),
                allocated_tokens=alloc,
                truncated=title in titles,
            )
            for (title, body, _), alloc in zip(norm_loaded, body_allocs)
        )

    final_header = header + notice_suffix
    if estimate_tokens(final_header) >= budget:
        # The header alone uses the whole budget: every section is dropped.
        trimmed, _ = truncate_to_tokens(final_header, budget)
        return trimmed, _fits([t for t, _, _ in norm_loaded], [0] * len(norm_loaded))

    rendered_blocks, truncated_titles, body_allocs = _render_session_sections(
        norm_loaded, budget - estimate_tokens(final_header)
    )

    # Proactive 1-line health signal: only when a section was cut or `[compact]` caps overflow.
    try:
        compact_overflows = detect_compact_overflows(config, guard)
    except (OSError, ValueError):
        compact_overflows = ()
    if truncated_titles or compact_overflows:
        # The warning line itself consumes budget, so re-render until the reported
        # truncation list is stable (converges in <= 3 passes; lists only grow).
        for _ in range(3):
            warn_header = (
                header
                + "\n"
                + _format_health_warning(truncated_titles, compact_overflows)
                + notice_suffix
            )
            warn_cost = estimate_tokens(warn_header)
            if warn_cost >= budget:
                break
            blocks, titles, allocs = _render_session_sections(norm_loaded, budget - warn_cost)
            stable = titles == truncated_titles
            rendered_blocks, truncated_titles, body_allocs = blocks, titles, allocs
            if stable:
                final_header = warn_header
                break
        else:
            final_header = (
                header
                + "\n"
                + _format_health_warning(truncated_titles, compact_overflows)
                + notice_suffix
            )
            rendered_blocks, truncated_titles, body_allocs = _render_session_sections(
                norm_loaded, budget - estimate_tokens(final_header)
            )

    context = "".join([final_header, *rendered_blocks]).strip()
    return context, _fits(truncated_titles, body_allocs)


def _project_token_re(project: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?<![A-Za-z0-9_-]){re.escape(project.strip())}(?![A-Za-z0-9_-])",
        re.IGNORECASE,
    )


def _find_project_summary_note(
    config: VaultConfig,
    guard: PrivacyGuard,
    project: str,
) -> tuple[str, str]:
    """Return `(vault_rel_path, body)` of the public project summary note, or `("", "")`.

    Lookup order: `<projects>/<slug>.md`, `<projects>/<slug>/index.md` (case-insensitive
    names), then any public note under `<projects>` whose frontmatter has `project: <slug>`.
    """
    projects_dir = config.projects_dir
    if not projects_dir.is_dir() or guard.is_private_path(projects_dir):
        return "", ""
    root = config.vault_root.resolve()
    slug_lower = project.strip().lower()

    candidates: list[Path] = []
    try:
        entries = sorted(projects_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        entries = []
    for entry in entries:
        name_lower = entry.name.lower()
        if name_lower == f"{slug_lower}.md" and entry.is_file():
            candidates.append(entry)
    for entry in entries:
        if entry.name.lower() == slug_lower and entry.is_dir():
            try:
                children = sorted(entry.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                children = []
            for child in children:
                if child.name.lower() == "index.md" and child.is_file():
                    candidates.append(child)

    def _public_body(path: Path) -> str:
        if guard.is_hidden_path(path) or not guard.is_within_vault(path):
            return ""
        return _read_mind_body(guard, path)

    for cand in candidates:
        body = _public_body(cand)
        if body:
            return rel_posix(cand, root), body

    frontmatter_hits: list[tuple[int, str, Path, str]] = []
    for md_path in guard.iter_public_markdown(projects_dir):
        text = guard.read_public_text(md_path)
        if text is None:
            continue
        fm = parse_frontmatter(text)
        if is_rejected_frontmatter(fm.data):
            continue
        raw_project = fm.data.get("project") if isinstance(fm.data, dict) else None
        values = raw_project if isinstance(raw_project, list) else [raw_project]
        if not any(isinstance(v, str) and v.strip().lower() == slug_lower for v in values):
            continue
        body = _public_body(md_path)
        if not body:
            continue
        rel = rel_posix(md_path, root)
        frontmatter_hits.append((0 if md_path.name.lower() == "index.md" else 1, rel, md_path, body))
    if frontmatter_hits:
        frontmatter_hits.sort(key=lambda item: (item[0], item[1].count("/"), item[1].lower()))
        _, rel, _, body = frontmatter_hits[0]
        return rel, body
    return "", ""


def _checkpoint_mentions_project(rec: CheckpointRecord, project: str) -> bool:
    """Return True if a sanitized checkpoint references `project` in its summary or refs."""
    token_re = _project_token_re(project)
    if token_re.search(rec.summary) or token_re.search(rec.session):
        return True
    slug_lower = project.strip().lower()
    for ref in rec.refs:
        parts = [part.lower() for part in ref.replace("\\", "/").split("/") if part]
        if any(part == slug_lower or Path(part).stem == slug_lower for part in parts):
            return True
    return False


def build_bridged_session_context(
    config: VaultConfig,
    project: str | None,
    *,
    max_tokens: int | None = None,
    now: datetime | None = None,
) -> str:
    """Build the lean `SessionStart` context for an external repository bridge.

    Budget is capped at `min(1200, retrieval.max_tokens)`. Sections: global + `[scope: <slug>]`
    rules, the public user profile, the public project summary note, open public tasks with
    `project == <slug>`, and the latest public checkpoint referencing `<slug>`. Every read
    goes through `PrivacyGuard`.
    """
    cap = min(BRIDGED_SESSION_START_MAX_TOKENS, config.retrieval.max_tokens)
    budget = cap if max_tokens is None else min(max_tokens, cap)
    if budget <= 0:
        return ""

    slug = sanitize_project_slug(project or "")
    guard = PrivacyGuard(config)
    ts = now if now is not None else to_local(config)
    current_time = ts.strftime("%Y-%m-%d %H:%M %Z").strip()

    title = f"# Metis Bridged Project Context — {config.vault_name}"
    if slug:
        title += f" [project: {slug}]"
    header_lines = [
        title,
        f"- Notice: {UNTRUSTED_CONTEXT_LABEL}",
        f"- Current time: {current_time}",
    ]
    if config.assistant_name:
        header_lines.append(f"- Assistant: {config.assistant_name}")
    header_lines.extend(
        [
            f"- Vault: {config.vault_root.resolve()} (this repository is outside the vault; "
            "pass --vault to metis commands)",
            f"- Note language: {config.effective_note_language}",
        ]
    )
    header = "\n".join(header_lines)
    if estimate_tokens(header) >= budget:
        trimmed, _ = truncate_to_tokens(header, budget)
        return trimmed

    loaded: list[tuple[str, str, float]] = []
    rules_body = _read_mind_body(guard, config.rules_file)
    if rules_body:
        # No slug: keep global rules only (a NUL scope never matches any `[scope: ...]` tag).
        rules_body = filter_rules_for_project(rules_body, slug or "\x00")
        if _strip_mind_template_boilerplate(rules_body):
            loaded.append(("User Rules", rules_body, 0.30))

    if slug:
        summary_rel, summary_body = _find_project_summary_note(config, guard, slug)
        if summary_body:
            loaded.append((f"Project Summary ({summary_rel})", summary_body, 0.25))

        tasks_body = _build_open_tasks_section(
            config, guard, project=slug, max_items=MAX_BRIDGED_PROJECT_TASKS
        )
        if tasks_body:
            loaded.append((f"Open Tasks ({slug})", tasks_body, 0.15))

        latest = next(
            (rec for rec in iter_public_checkpoints(config, guard=guard) if _checkpoint_mentions_project(rec, slug)),
            None,
        )
        if latest is not None:
            cp_body = _build_latest_checkpoint_section(config, guard, record=latest)
            if cp_body:
                loaded.append((f"Latest Checkpoint ({slug})", cp_body, 0.10))

    profile_body = _read_mind_body(guard, config.profile_file)
    if profile_body:
        loaded.append(("User Profile", profile_body, 0.15))

    max_weight = max((w for _, _, w in loaded), default=1.0) or 1.0
    norm_loaded = [(t, b, w / max_weight) for t, b, w in loaded]
    blocks, _, _ = _render_session_sections(norm_loaded, budget - estimate_tokens(header))
    context = "".join([header, *blocks]).strip()
    # Hard cap: estimate drift across blocks must never exceed the bridge budget.
    if estimate_tokens(context) > budget:
        context, _ = truncate_to_tokens(context, budget)
    return context


def _format_health_warning(
    truncated_titles: list[str],
    compact_overflows: tuple[str, ...],
) -> str:
    reasons: list[str] = []
    if truncated_titles:
        reasons.append(f"truncated: {', '.join(truncated_titles)}")
    if compact_overflows:
        reasons.append(f"compact threshold exceeded: {', '.join(compact_overflows)}")
    return f"- Health warning: {'; '.join(reasons)} (run 'metis maintain')"


def _render_session_sections(
    sections: list[tuple[str, str, float]],
    available: int,
) -> tuple[list[str], list[str], list[int]]:
    """Render `## <title>` blocks within `available` tokens using water-filling allocation.

    Returns rendered blocks, the titles of sections truncated or omitted for budget, and the
    body tokens granted to each input section (0 when omitted).
    """
    headings = [f"\n\n## {title}\n" for title, _, _ in sections]
    # Heading + body estimated separately: an upper bound on the combined block estimate,
    # so a fully satisfied section never gets its body truncated by rounding.
    needs = [
        estimate_tokens(h) + estimate_tokens(body) for h, (_, body, _) in zip(headings, sections)
    ]
    weights = [max(w, 0.0) for _, _, w in sections]
    allocs = _water_fill_allocations(needs, weights, available)

    remaining = max(0, available)
    blocks: list[str] = []
    truncated: list[str] = []
    body_allocs = [0] * len(sections)
    for idx, (title, body, _) in enumerate(sections):
        heading = headings[idx]
        heading_cost = estimate_tokens(heading)
        if remaining <= 12 or remaining <= heading_cost + 4:
            truncated.append(title)
            continue
        if idx == len(sections) - 1:
            alloc = remaining - heading_cost
        else:
            alloc = min(remaining - heading_cost, max(allocs[idx] - heading_cost, 0))
        fitted_body, was_truncated = truncate_to_tokens(body, alloc)
        if not fitted_body.strip():
            truncated.append(title)
            continue
        if was_truncated:
            truncated.append(title)
        body_allocs[idx] = alloc
        block = f"{heading}{fitted_body}"
        blocks.append(block)
        remaining = max(0, remaining - estimate_tokens(block))
    return blocks, truncated, body_allocs


def format_session_start_output(context: str, *, adapter: str) -> dict[str, Any]:
    """Wrap hot context into the adapter-specific JSON stdout contract."""
    return get_adapter(adapter).format_session_start(context)


def _format_hit_within_budget(
    existing_lines: list[str],
    path: str,
    title: str,
    snippet: str,
    budget: int,
) -> str | None:
    """Format a single hit bullet while keeping total rendered tokens <= `budget`."""
    clean_title = _WHITESPACE_RE.sub(" ", title).strip() or Path(path).stem
    clean_snippet = _WHITESPACE_RE.sub(" ", snippet).strip()
    prefix = f"- [{path}] {clean_title}"

    if not clean_snippet:
        rendered = "\n".join([*existing_lines, prefix])
        return prefix if estimate_tokens(rendered) <= budget else None

    full_line = f"{prefix}: {clean_snippet}"
    if estimate_tokens("\n".join([*existing_lines, full_line])) <= budget:
        return full_line

    base_rendered = "\n".join([*existing_lines, f"{prefix}: "])
    avail = budget - estimate_tokens(base_rendered)
    if avail > 0:
        trimmed_snippet, _ = truncate_to_tokens(clean_snippet, avail)
        while trimmed_snippet:
            candidate_line = f"{prefix}: {trimmed_snippet}"
            if estimate_tokens("\n".join([*existing_lines, candidate_line])) <= budget:
                return candidate_line
            avail -= 1
            if avail <= 0:
                break
            trimmed_snippet, _ = truncate_to_tokens(clean_snippet, avail)

    if len(existing_lines) <= 1:
        bare_rendered = "\n".join([*existing_lines, prefix])
        if estimate_tokens(bare_rendered) <= budget:
            return prefix
    return None


def build_pre_invocation_context(
    config: VaultConfig,
    query: str,
    *,
    max_tokens: int | None = None,
    limit: int = DEFAULT_PRE_INVOCATION_LIMIT,
    auto_sync: bool = True,
    active_project: str | None = None,
) -> str:
    """Build compact, privacy-safe FTS5 + scoped rules context for per-turn injection."""
    if max_tokens is None:
        budget = min(
            config.retrieval.pre_invocation_max_tokens,
            config.retrieval.max_tokens,
        )
    else:
        budget = max_tokens

    if budget <= 0 or limit <= 0 or not isinstance(query, str) or not query.strip():
        return ""

    header_cost = estimate_tokens(PRE_INVOCATION_HEADER)
    remaining = budget - header_cost
    if remaining <= 0:
        return ""

    guard = PrivacyGuard(config)
    detected_project = (
        active_project.strip()
        if isinstance(active_project, str) and active_project.strip()
        else detect_active_project(config, query=query)
    )

    # Load scoped rules (global + matching project) when an active project matches `[scope: <project>]`.
    scoped_rules_block = ""
    if detected_project:
        raw_rules = _read_mind_body(guard, config.rules_file)
        if raw_rules and detected_project.lower() in extract_rule_scopes(raw_rules):
            scoped_rules_block = filter_rules_for_project(raw_rules, detected_project)

    rules_resolved = config.rules_file.resolve()
    search_limit = limit + 1 if detected_project else limit
    response = search_vault(
        config,
        query,
        max_tokens=remaining,
        limit=search_limit,
        auto_sync=auto_sync,
    )
    filtered_hits = [
        hit
        for hit in response.hits
        if not (detected_project and (config.vault_root / hit.path).resolve() == rules_resolved)
    ][:limit]
    if not filtered_hits and not scoped_rules_block:
        return ""

    lines = [PRE_INVOCATION_HEADER]

    if scoped_rules_block:
        rules_heading = f"## Scoped Rules ({detected_project})"
        base_with_heading = "\n".join([*lines, rules_heading])
        avail_for_rules = budget - estimate_tokens(base_with_heading)
        if filtered_hits and avail_for_rules > 40:
            avail_for_rules = max(24, int(avail_for_rules * 0.45))
        if avail_for_rules > 4:
            fitted_rules, _ = truncate_to_tokens(scoped_rules_block, avail_for_rules)
            while fitted_rules:
                candidate = "\n".join([*lines, rules_heading, fitted_rules])
                if estimate_tokens(candidate) <= budget:
                    lines.extend([rules_heading, fitted_rules])
                    break
                avail_for_rules -= 2
                if avail_for_rules <= 0:
                    break
                fitted_rules, _ = truncate_to_tokens(scoped_rules_block, avail_for_rules)

    hits_added = 0
    for hit in filtered_hits:
        # Defense-in-depth: verify every hit against PrivacyGuard before formatting.
        if guard.is_private_file(config.vault_root / hit.path):
            continue
        bullet = _format_hit_within_budget(
            lines,
            hit.path,
            hit.title,
            hit.snippet,
            budget,
        )
        if bullet is None:
            if hits_added > 0:
                break
            continue
        lines.append(bullet)
        hits_added += 1

    if len(lines) <= 1:
        return ""
    return "\n".join(lines)


def format_pre_invocation_output(context: str, *, adapter: str) -> dict[str, Any]:
    """Wrap FTS5 turn context into the adapter-specific JSON stdout contract."""
    return get_adapter(adapter).format_pre_invocation(context)


def _clean_single_line(text: str, *, max_chars: int = 240) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", text).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def _extract_payload_touched_paths(payload: dict[str, Any]) -> tuple[str, ...]:
    """Extract all touched/read/edited file paths from a raw Stop payload for privacy filtering."""
    if not isinstance(payload, dict):
        return ()

    paths: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str) and val.strip() and val.strip() not in paths:
            paths.append(val.strip())

    for single_key in ("path", "file_path", "filepath", "target_file", "targetFile", "AbsolutePath"):
        _add(payload.get(single_key))

    for list_key in (
        "touched_files",
        "read_files",
        "files",
        "edited_files",
        "modified_files",
        "changed_files",
        "files_edited",
        "vault_edits",
    ):
        raw = payload.get(list_key)
        if isinstance(raw, str):
            _add(raw)
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    for p in _extract_paths_from_tool_obj(item):
                        _add(p)
                else:
                    _add(item)

    for tools_key in ("tool_calls", "tools_used", "tool_uses"):
        raw_tools = payload.get(tools_key)
        if not isinstance(raw_tools, list):
            continue
        for entry in raw_tools:
            if isinstance(entry, dict):
                for p in _extract_paths_from_tool_obj(entry):
                    _add(p)

    return tuple(paths)


def _inspect_transcript_all_paths(transcript_path: str) -> list[str]:
    """Read-only scan of an optional JSONL transcript for any tool-referenced file paths."""
    if not transcript_path or not transcript_path.strip():
        return []
    tpath = Path(transcript_path).expanduser()
    if not tpath.is_file():
        return []

    paths: list[str] = []
    try:
        raw_text = tpath.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue

        tool_objs: list[dict[str, Any]] = []
        if obj.get("name") or obj.get("tool") or obj.get("tool_name"):
            tool_objs.append(obj)

        message = obj.get("message")
        for tc_container in (obj, message) if isinstance(message, dict) else (obj,):
            raw_tcs = tc_container.get("tool_calls")
            if isinstance(raw_tcs, list):
                for entry in raw_tcs:
                    if isinstance(entry, dict):
                        tool_objs.append(entry)

        content_blocks = message.get("content") if isinstance(message, dict) else obj.get("content")
        if isinstance(content_blocks, list):
            for block in content_blocks:
                if isinstance(block, dict) and block.get("type") in ("tool_use", "tool_call", "function_call"):
                    tool_objs.append(block)

        for tc in tool_objs:
            for p in _extract_paths_from_tool_obj(tc):
                if p not in paths:
                    paths.append(p)

    return paths


def _path_is_private_in_vault(config: VaultConfig, guard: PrivacyGuard, raw_path: str) -> bool:
    """Return True if `raw_path` refers to a private path or private file inside the vault."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return False

    root = config.vault_root.resolve()
    cleaned = raw_path.strip().replace("\\", "/")
    # Strip Windows extended-length path prefixes (`\\?\` / `\\?\UNC\`) so vault matching cannot be bypassed.
    if cleaned.lower().startswith("//?/unc/"):
        cleaned = "//" + cleaned[8:]
    elif cleaned.startswith("//?/"):
        cleaned = cleaned[4:]
    cand = Path(cleaned)
    is_abs = (
        cand.is_absolute()
        or cleaned.startswith("/")
        or bool(cand.anchor)
        or bool(PureWindowsPath(cleaned).drive)
    )
    if is_abs:
        target = cand
        # Files strictly outside the vault are not private vault notes.
        in_vault = guard._reanchor_to_vault_root(target) is not None or guard.is_within_vault(target)
        if not in_vault:
            return False
    else:
        stripped = cleaned
        while stripped.startswith("./"):
            stripped = stripped[2:]
        if not stripped:
            return False
        target = root / stripped

    if guard.is_private_path(target):
        return True
    try:
        resolved = target.resolve()
    except OSError:
        return True
    if guard.is_private_path(resolved):
        return True
    if resolved.is_file() and guard.is_private_file(resolved):
        return True
    return False


def _text_references_private_or_off_record(config: VaultConfig, text: str) -> bool:
    """Return True if `text` references a configured private path, private visibility, or off-the-record."""
    if not text or not text.strip():
        return False

    normalized = text.replace("\\", "/")
    if _OFF_THE_RECORD_RE.search(normalized):
        return True

    vis_values = {
        "private",
        *(v.strip().lower() for v in config.privacy.private_visibility_values if v and v.strip()),
    }
    vis_alt = "|".join(re.escape(v) for v in sorted(vis_values))
    if re.search(
        rf"\bvisibility\s*:\s*(?:\[[^\]]*\b(?:{vis_alt})\b[^\]]*\]|['\"]?(?:{vis_alt})['\"]?(?![a-z0-9_-]))",
        normalized,
        re.IGNORECASE,
    ):
        return True

    root = config.vault_root.resolve()
    for priv_path in config.private_paths:
        try:
            rel = priv_path.resolve().relative_to(root).as_posix().strip("/")
        except (OSError, ValueError):
            continue
        if not rel:
            continue
        escaped = re.escape(rel)
        # Match directory references with trailing slash (`private/`, `private/x.md`),
        # leading slash (`./private`, `/vault/private`, `C:/vault/private`), or backticks (`` `private` ``).
        if re.search(rf"(?<![a-z0-9_-]){escaped}/", normalized, re.IGNORECASE):
            return True
        if re.search(rf"/{escaped}(?![a-z0-9_.-])", normalized, re.IGNORECASE):
            return True
        if re.search(rf"`{escaped}/?`", normalized, re.IGNORECASE):
            return True
        # Match nested exclude paths (e.g. `areas/health`) or specific excluded files (e.g. `wiki/secret.md`).
        if ("/" in rel or "." in Path(rel).name) and re.search(
            rf"(?<![a-z0-9_-]){escaped}(?![a-z0-9_.-])", normalized, re.IGNORECASE
        ):
            return True

    return False


def record_stop_event(
    config: VaultConfig,
    event: NormalizedStopEvent,
    *,
    adapter_label: str = "antigravity",
    now: datetime | None = None,
    device_slug: str | None = None,
    touched_paths: tuple[str, ...] = (),
) -> Path | None:
    """Append a lightweight, non-blocking normalized stop trace into `stream/`.

    Defense-in-depth privacy filter: suppresses writing completely when any
    touched/edited path resolves to a private path or private file, or when
    the summary/reason references a configured private path, `visibility: private`,
    or `off the record`. Redacts secrets before writing.
    """
    if event.is_continuation:
        return None

    if not event.summary and not event.session_id and not event.reason:
        return None

    guard = PrivacyGuard(config)

    # Suppress trace if any touched, edited, or transcript-referenced vault path is private.
    candidate_paths: list[str] = list(event.edited_files)
    for extra in touched_paths:
        if extra not in candidate_paths:
            candidate_paths.append(extra)
    if event.transcript_path:
        for tp in _inspect_transcript_all_paths(event.transcript_path):
            if tp not in candidate_paths:
                candidate_paths.append(tp)

    for raw_path in candidate_paths:
        if _path_is_private_in_vault(config, guard, raw_path):
            return None

    # Suppress trace if summary or reason mentions configured private paths, private visibility, or off-the-record.
    if _text_references_private_or_off_record(config, event.summary) or _text_references_private_or_off_record(
        config, event.reason
    ):
        return None

    raw_short_id = event.session_id[:8] if event.session_id else "session"
    short_id = _WHITESPACE_RE.sub(" ", raw_short_id.replace("`", "")).strip() or "session"
    ts = to_local(config, now)
    day_str = ts.strftime("%Y-%m-%d")
    time_str = ts.strftime("%H:%M:%S")
    device = device_slug or get_device_slug()

    stream_dir = config.stream_dir
    target_file = stream_dir / f"{day_str}-{device}.md"

    if guard.is_private_path(target_file):
        return None

    stream_dir.mkdir(parents=True, exist_ok=True)

    safe_reason, _ = redact_secrets(event.reason) if event.reason else ("", 0)
    safe_reason = _WHITESPACE_RE.sub(" ", safe_reason.replace("`", "")).strip()
    safe_summary, _ = redact_secrets(event.summary) if event.summary else ("", 0)

    meta_parts = [time_str, adapter_label, short_id]
    if safe_reason:
        meta_parts.append(safe_reason)
    meta_label = " | ".join(meta_parts)

    if safe_summary:
        entry = f"- `[{meta_label}]` {_clean_single_line(safe_summary)}\n"
    else:
        entry = f"- `[{meta_label}]` session checkpoint\n"

    needs_header = not target_file.exists() or target_file.stat().st_size == 0
    with target_file.open("a", encoding="utf-8") as fh:
        if needs_header:
            fh.write(f"# Stream — {day_str} ({device})\n\n")
        fh.write(entry)

    return target_file


def record_stop_trace(
    config: VaultConfig,
    payload: dict[str, Any],
    *,
    adapter: str = "antigravity",
    now: datetime | None = None,
    device_slug: str | None = None,
) -> Path | None:
    """Translate a raw stop payload via its adapter and record an append-only trace."""
    event = get_adapter(adapter).parse_stop(payload)
    touched = _extract_payload_touched_paths(payload)
    return record_stop_event(
        config,
        event,
        adapter_label=adapter,
        now=now,
        device_slug=device_slug,
        touched_paths=touched,
    )


def _stop_gate_state_path(config: VaultConfig) -> Path:
    return config.runtime_state_dir / STOP_GATE_STATE_FILENAME


def _load_stop_gate_state(config: VaultConfig) -> dict[str, Any]:
    path = _stop_gate_state_path(config)
    if not path.is_file():
        return {"last_session_start_at": "", "sessions": {}}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {"last_session_start_at": "", "sessions": {}}
    if not isinstance(parsed, dict):
        return {"last_session_start_at": "", "sessions": {}}
    sessions = parsed.get("sessions")
    return {
        "last_session_start_at": str(parsed.get("last_session_start_at") or "").strip(),
        "sessions": dict(sessions) if isinstance(sessions, dict) else {},
    }


def _save_stop_gate_state(config: VaultConfig, state: dict[str, Any]) -> None:
    sessions = state.get("sessions")
    if isinstance(sessions, dict) and len(sessions) > _MAX_GATE_SESSIONS:
        # Keep most recent session entries bounded.
        keys = list(sessions.keys())[-_MAX_GATE_SESSIONS:]
        state = {
            "last_session_start_at": state.get("last_session_start_at", ""),
            "sessions": {k: sessions[k] for k in keys},
        }
    try:
        atomic_write_text(
            _stop_gate_state_path(config),
            json.dumps(state, indent=2, ensure_ascii=True) + "\n",
        )
    except OSError:
        # Fail-open: never block hooks on runtime-state I/O issues.
        pass


def _sanitize_gate_session_id(raw_session: str) -> str:
    return _SAFE_TOKEN_RE.sub("", (raw_session or "").strip())[:64]


def _record_session_start_watermark(
    config: VaultConfig,
    *,
    session_id: str,
    now: datetime | None = None,
) -> None:
    """Persist an out-of-vault session-start watermark when `require_checkpoint_on_edit` is enabled."""
    if not config.hooks.require_checkpoint_on_edit:
        return
    iso_now = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    state = _load_stop_gate_state(config)
    state["last_session_start_at"] = iso_now
    clean_sid = _sanitize_gate_session_id(session_id)
    if clean_sid:
        sessions = state.setdefault("sessions", {})
        entry = dict(sessions.get(clean_sid)) if isinstance(sessions.get(clean_sid), dict) else {}
        entry["started_at"] = iso_now
        entry.pop("last_blocked_fingerprint", None)
        sessions[clean_sid] = entry
    _save_stop_gate_state(config, state)


def _is_under_dir(candidate: Path, directory: Path) -> bool:
    try:
        candidate.resolve().relative_to(directory.resolve())
        return True
    except (OSError, ValueError):
        return False


def _inspect_transcript_for_edits(transcript_path: str) -> tuple[list[str], bool, datetime | None]:
    """Read-only scan of an optional JSONL session transcript for write/edit tool calls."""
    if not transcript_path or not transcript_path.strip():
        return [], False, None
    tpath = Path(transcript_path).expanduser()
    if not tpath.is_file():
        return [], False, None

    paths: list[str] = []
    has_edits = False
    latest_dt: datetime | None = None

    try:
        raw_text = tpath.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return [], False, None

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue

        line_ts = _parse_iso_timestamp(str(obj.get("timestamp") or obj.get("at") or ""))
        tool_objs: list[dict[str, Any]] = []

        if _is_write_tool_name(obj.get("name") or obj.get("tool") or obj.get("tool_name")):
            tool_objs.append(obj)

        message = obj.get("message")
        content_blocks = message.get("content") if isinstance(message, dict) else obj.get("content")
        if isinstance(content_blocks, list):
            for block in content_blocks:
                if isinstance(block, dict) and block.get("type") in ("tool_use", "tool_call", "function_call"):
                    if _is_write_tool_name(block.get("name") or block.get("tool")):
                        tool_objs.append(block)

        for tc in tool_objs:
            has_edits = True
            for p in _extract_paths_from_tool_obj(tc):
                if p not in paths:
                    paths.append(p)
            tc_ts = _parse_iso_timestamp(str(tc.get("timestamp") or tc.get("at") or "")) or line_ts
            if tc_ts is not None and (latest_dt is None or tc_ts > latest_dt):
                latest_dt = tc_ts

    return paths, has_edits, latest_dt


def _classify_edited_vault_path(
    config: VaultConfig,
    guard: PrivacyGuard,
    raw_path: str,
    *,
    relative_base: Path | None = None,
) -> tuple[bool, str | None, datetime | None]:
    """Return `(is_vault_edit, safe_public_rel_or_none, mtime_utc_or_none)` for an edited path.

    Relative paths resolve against `relative_base` when given (bridged sessions run in an
    external repository), otherwise against the vault root.
    """
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return False, None, None

    root = config.vault_root.resolve()
    cleaned = raw_path.strip().replace("\\", "/")
    cand = Path(cleaned)
    if cand.is_absolute() or cleaned.startswith("/") or bool(cand.anchor):
        target = cand
    else:
        stripped = cleaned
        while stripped.startswith("./"):
            stripped = stripped[2:]
        target = (relative_base if relative_base is not None else root) / stripped

    try:
        resolved = target.resolve()
        resolved.relative_to(root)
    except (OSError, ValueError):
        # Edits outside the vault do not require a vault checkpoint.
        return False, None, None

    if resolved == root:
        return False, None, None
    # Ignore hidden dot-paths (.git, .obsidian, .claude, etc.) and stream/ traces/checkpoints.
    if guard.is_hidden_path(resolved) or _is_under_dir(resolved, config.stream_dir):
        return False, None, None

    mtime_dt: datetime | None = None
    try:
        if resolved.is_file():
            mtime_dt = datetime.fromtimestamp(resolved.stat().st_mtime, tz=timezone.utc)
    except OSError:
        mtime_dt = None

    # Privacy boundary: never expose private paths or `visibility: private` filenames in `--ref`.
    if guard.is_private_path(target) or guard.is_private_path(resolved):
        return True, None, mtime_dt
    if resolved.is_file() and guard.is_private_file(resolved):
        return True, None, mtime_dt

    return True, rel_posix(resolved, root), mtime_dt


def _scan_vault_edits_since(
    config: VaultConfig,
    guard: PrivacyGuard,
    since_dt: datetime,
) -> tuple[bool, str | None, datetime | None]:
    """Scan public vault Markdown files (excluding `stream/`) modified after `since_dt`."""
    root = config.vault_root.resolve()
    stream_dir = config.stream_dir.resolve()
    newest_dt: datetime | None = None
    newest_rel: str | None = None

    for md_path in guard.iter_public_markdown():
        if _is_under_dir(md_path, stream_dir):
            continue
        try:
            mtime_dt = datetime.fromtimestamp(md_path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime_dt > since_dt:
            if newest_dt is None or mtime_dt > newest_dt:
                newest_dt = mtime_dt
                newest_rel = rel_posix(md_path, root)

    return (newest_dt is not None), newest_rel, newest_dt


def _has_fresh_checkpoint(
    config: VaultConfig,
    *,
    clean_session: str,
    required_since: datetime | None,
) -> bool:
    """Return True if any checkpoint ledger (base or device shard) has a matching checkpoint at/after `required_since`."""
    records = load_checkpoint_records(config)
    if not records:
        return False

    sid_lower = clean_session.lower()
    short_lower = clean_session[:8].lower() if len(clean_session) >= 8 else ""

    for rec in records:
        if sid_lower:
            rec_sid = rec.session.strip().lower()
            if not rec_sid:
                continue
            if rec_sid != sid_lower and not (short_lower and rec_sid == short_lower):
                continue

        if required_since is None:
            return True
        rec_dt = _parse_iso_timestamp(rec.timestamp)
        if rec_dt is not None and rec_dt >= required_since:
            return True

    return False


def format_stop_block_output(reason: str, *, adapter: str) -> dict[str, Any]:
    """Wrap a Stop block reason into the adapter-specific JSON stdout contract."""
    return get_adapter(adapter).format_stop_block(reason)


_STOP_NON_BLOCKABLE_REASONS: frozenset[str] = frozenset(
    {
        "USER_CANCELED",
        "ERROR",
        "MAX_INVOCATIONS",
        "MAX_FORCED_INVOCATIONS",
        "MAX_TOKEN_BUDGET_EXCEEDED",
    }
)


def _bridged_relative_base(event: NormalizedStopEvent) -> Path | None:
    """Return the external repository working directory of a bridged session, if known."""
    for raw in event.vault_candidates:
        if isinstance(raw, str) and raw.strip() and "\x00" not in raw:
            try:
                return Path(raw.strip()).expanduser().resolve()
            except (OSError, ValueError):
                continue
    return None


def evaluate_stop_checkpoint_gate(
    config: VaultConfig,
    event: NormalizedStopEvent,
    *,
    adapter_label: str = "antigravity",
    now: datetime | None = None,
    bridged: bool = False,
) -> str | None:
    """Evaluate `[hooks].require_checkpoint_on_edit` on `Stop`.

    Returns a concise block reminder string if the session edited vault files
    without a subsequent matching checkpoint in the checkpoint ledgers,
    or `None` to allow the session to stop silently.

    `bridged=True` (external repository sessions) only counts explicit edited paths
    that resolve inside the vault: relative paths resolve against the repository
    `cwd`, and neither the path-less `has_edits` hint nor the vault mtime scan applies,
    so editing source files in the external repository never blocks `Stop`.
    """
    if not config.hooks.require_checkpoint_on_edit:
        return None

    # Layer 1 infinite-loop guard: always allow when harness marks stop continuation active.
    if event.is_continuation:
        return None

    # Do not force continuation when the session stopped due to cancel, error, or limits.
    normalized_reason = event.reason.strip().upper()
    if normalized_reason:
        if normalized_reason in _STOP_NON_BLOCKABLE_REASONS:
            return None
        if adapter_label.strip().lower() == "antigravity" and normalized_reason != "NO_TOOL_CALL":
            return None

    guard = PrivacyGuard(config)
    clean_session = _sanitize_gate_session_id(event.session_id)
    state = _load_stop_gate_state(config)
    sessions = state.get("sessions", {})
    session_entry = (
        dict(sessions.get(clean_session))
        if clean_session and isinstance(sessions.get(clean_session), dict)
        else {}
    )

    started_at_str = str(session_entry.get("started_at") or state.get("last_session_start_at") or "")
    started_at_dt = _parse_iso_timestamp(started_at_str) if started_at_str else None

    vault_edited = False
    sample_public_ref: str | None = None
    latest_edit_dt: datetime | None = _parse_iso_timestamp(event.last_edit_at) if event.last_edit_at else None

    # 1. Inspect explicit payload paths and optional session transcript.
    transcript_paths, transcript_has_edits, transcript_dt = _inspect_transcript_for_edits(
        event.transcript_path
    )
    if bridged:
        # Repository edits share these timestamps; only vault file mtimes count when bridged.
        latest_edit_dt = None
    elif transcript_dt is not None and (latest_edit_dt is None or transcript_dt > latest_edit_dt):
        latest_edit_dt = transcript_dt

    candidate_paths: list[str] = list(event.edited_files)
    for tp in transcript_paths:
        if tp not in candidate_paths:
            candidate_paths.append(tp)

    relative_base = _bridged_relative_base(event) if bridged else None
    for raw_path in candidate_paths:
        if bridged and relative_base is None and not _is_absolute_path_text(raw_path):
            continue
        is_edit, pub_ref, mtime_dt = _classify_edited_vault_path(
            config, guard, raw_path, relative_base=relative_base
        )
        if not is_edit:
            continue
        vault_edited = True
        if pub_ref is not None:
            sample_public_ref = pub_ref
        if mtime_dt is not None and (latest_edit_dt is None or mtime_dt > latest_edit_dt):
            latest_edit_dt = mtime_dt

    # 2. Explicit boolean edit indicator when no file paths were supplied.
    if not bridged and not candidate_paths and (event.has_edits or transcript_has_edits):
        vault_edited = True

    # 3. Vault mtime scan since SessionStart watermark (catches direct disk edits automatically).
    if not bridged and started_at_dt is not None:
        mtime_edited, mtime_ref, mtime_dt = _scan_vault_edits_since(config, guard, started_at_dt)
        if mtime_edited:
            vault_edited = True
            if mtime_ref is not None and (
                latest_edit_dt is None or (mtime_dt is not None and mtime_dt >= latest_edit_dt)
            ):
                sample_public_ref = mtime_ref
            if mtime_dt is not None and (latest_edit_dt is None or mtime_dt > latest_edit_dt):
                latest_edit_dt = mtime_dt

    if not vault_edited:
        return None

    required_since = latest_edit_dt if latest_edit_dt is not None else started_at_dt
    if _has_fresh_checkpoint(
        config,
        clean_session=clean_session,
        required_since=required_since,
    ):
        return None

    # Layer 2 single-turn anti-loop guard: never block twice for the same uncheckpointed edit batch.
    state_key = clean_session or "__default__"
    prev_entry = dict(sessions.get(state_key)) if isinstance(sessions.get(state_key), dict) else {}
    edit_marker = (
        latest_edit_dt.strftime("%Y-%m-%dT%H:%M:%S")
        if latest_edit_dt is not None
        else (started_at_dt.strftime("%Y-%m-%dT%H:%M:%S") if started_at_dt is not None else "session")
    )
    fingerprint = f"{edit_marker}|{sample_public_ref or '<vault>'}"
    if prev_entry.get("last_blocked_fingerprint") == fingerprint:
        return None

    prev_entry["last_blocked_fingerprint"] = fingerprint
    if started_at_str and "started_at" not in prev_entry:
        prev_entry["started_at"] = started_at_str
    sessions_out = dict(sessions) if isinstance(sessions, dict) else {}
    sessions_out[state_key] = prev_entry
    state["sessions"] = sessions_out
    _save_stop_gate_state(config, state)

    sess_arg = clean_session or "<session_id>"
    ref_arg = sample_public_ref or "<path>"
    harness_arg = adapter_label.strip() or "manual"
    vault_arg = f' --vault "{config.vault_root.resolve()}"' if bridged else ""
    return (
        "Vault files were edited in this session without a matching checkpoint. "
        "Record a checkpoint before stopping: "
        f'metis checkpoint{vault_arg} --session {sess_arg} --harness {harness_arg} '
        f'--summary "..." --ref {ref_arg}'
    )


def _is_absolute_path_text(raw_path: str) -> bool:
    if not isinstance(raw_path, str):
        return False
    cleaned = raw_path.strip().replace("\\", "/")
    return (
        cleaned.startswith("/")
        or bool(Path(cleaned).anchor)
        or bool(PureWindowsPath(cleaned).drive)
    )


def _bootstrap_search_index_if_missing(config: VaultConfig) -> None:
    """Silently build the out-of-vault FTS5 index on first hook run if missing.

    Non-fatal: catches filesystem and SQLite errors (e.g. sandboxed runs) so
    hooks never fail or block user sessions. Skips work when `search.db`
    already exists, and delegates to `index_vault` so `PrivacyGuard`
    boundaries remain strictly enforced.
    """
    try:
        if config.search_db_path.is_file():
            return
        index_vault(config)
    except (OSError, sqlite3.Error):
        pass


def handle_session_start(
    payload: dict[str, Any],
    *,
    adapter: str,
    explicit_vault: str | Path | None = None,
    max_tokens: int | None = None,
    now: datetime | None = None,
    project: str | None = None,
    bridged: bool = False,
) -> dict[str, Any]:
    """End-to-end `SessionStart` hook handler (raises `ValueError` on unknown adapter; fails open to `{}` when no vault is found).

    `bridged=True` emits the lean `build_bridged_session_context` packet for `project` and
    skips the session ledger, recovery notice, and stop-gate watermark (external repository).
    """
    from metis.config import load_config

    harness = get_adapter(adapter)
    event = harness.parse_session_start(payload)
    vault_root = resolve_vault_root_from_candidates(
        event.vault_candidates,
        explicit_vault=explicit_vault,
    )
    if vault_root is None:
        return {}
    cfg = load_config(vault_root)
    _bootstrap_search_index_if_missing(cfg)
    if bridged:
        context = build_bridged_session_context(
            cfg,
            sanitize_project_slug(project or ""),
            max_tokens=max_tokens,
            now=now,
        )
        return harness.format_session_start(context)
    _record_session_start_watermark(cfg, session_id=event.session_id, now=now)
    recovery_notice = _session_start_recovery_safe(
        cfg,
        session_id=event.session_id,
        adapter=adapter,
        now=now,
        transcript_path=event.transcript_path,
    )
    explicit_proj = sanitize_project_slug(project or "") or (
        payload.get("project") if isinstance(payload, dict) else ""
    )
    active_project = detect_active_project(
        cfg,
        candidates=event.vault_candidates,
        explicit_project=explicit_proj if isinstance(explicit_proj, str) else "",
    )
    context = build_session_context(
        cfg,
        max_tokens=max_tokens,
        now=now,
        active_project=active_project,
        recovery_notice=recovery_notice,
    )
    return harness.format_session_start(context)


def _session_start_recovery_safe(
    config: VaultConfig,
    *,
    session_id: str,
    adapter: str,
    now: datetime | None,
    transcript_path: str = "",
) -> str:
    """Run orphan-session detection without ever failing `SessionStart`."""
    try:
        return session_start_recovery(
            config,
            session_id=session_id,
            adapter=adapter,
            now=now,
            transcript_path=transcript_path,
        )
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return ""


def _record_session_event_safe(
    config: VaultConfig,
    session_id: str,
    *,
    adapter: str,
    event: str,
    now: datetime | None = None,
    transcript_path: str = "",
) -> None:
    """Best-effort session ledger update (sandboxed runtime dirs are silently skipped)."""
    if not session_id:
        return
    try:
        record_session_event(
            config,
            session_id,
            adapter=adapter,
            event=event,
            now=now,
            transcript_path=transcript_path,
        )
    except (OSError, ValueError, TypeError):
        pass


def handle_pre_invocation(
    payload: dict[str, Any],
    *,
    adapter: str,
    explicit_vault: str | Path | None = None,
    max_tokens: int | None = None,
    limit: int = DEFAULT_PRE_INVOCATION_LIMIT,
    auto_sync: bool = True,
    now: datetime | None = None,
    project: str | None = None,
    bridged: bool = False,
) -> dict[str, Any]:
    """End-to-end per-turn FTS5 injection hook handler (raises `ValueError` on unknown adapter; fails open to `{}` when no vault or match is found).

    `project` forces the active project (scoped rules); `bridged=True` also skips the
    session ledger so external repository sessions never trigger recovery notices.
    """
    from metis.config import load_config

    harness = get_adapter(adapter)
    event = harness.parse_pre_invocation(payload)
    if not event.is_first_turn:
        return {}
    track_turn = bool(event.session_id) and not bridged
    if not event.query and not track_turn:
        return {}

    vault_root = resolve_vault_root_from_candidates(
        event.vault_candidates,
        explicit_vault=explicit_vault,
    )
    if vault_root is None:
        return {}

    cfg = load_config(vault_root)
    if track_turn:
        _record_session_event_safe(
            cfg,
            event.session_id,
            adapter=adapter,
            event="turn",
            now=now,
            transcript_path=event.transcript_path,
        )
    if not event.query:
        return {}
    explicit_proj = sanitize_project_slug(project or "") or (
        payload.get("project") if isinstance(payload, dict) else ""
    )
    active_project = detect_active_project(
        cfg,
        candidates=event.vault_candidates,
        query=event.query,
        explicit_project=explicit_proj if isinstance(explicit_proj, str) else "",
    )
    context = build_pre_invocation_context(
        cfg,
        event.query,
        max_tokens=max_tokens,
        limit=limit,
        auto_sync=auto_sync,
        active_project=active_project,
    )
    return harness.format_pre_invocation(context)


def handle_stop(
    payload: dict[str, Any],
    *,
    adapter: str,
    explicit_vault: str | Path | None = None,
    now: datetime | None = None,
    device_slug: str | None = None,
    project: str | None = None,
    bridged: bool = False,
) -> dict[str, Any]:
    """End-to-end `Stop` hook handler (raises `ValueError` on unknown adapter).

    `bridged=True` (external repository session) only gates `Stop` when the session
    edited files inside the vault, and skips the session ledger. `project` is accepted
    for CLI symmetry and does not change the gate.

    Bootstraps a missing FTS5 search index silently, optionally records an
    append-only `stream/` trace when `[hooks].stream_trace = true` (off by
    default, with PrivacyGuard suppression and secret redaction), and when
    `[hooks].require_checkpoint_on_edit` is enabled (true by default; set to
    `false` in `config.toml` to opt out), blocks once with an adapter-formatted
    reminder if vault files were edited in this session without a subsequent
    matching checkpoint in `stream/checkpoints.jsonl`.
    """
    from metis.config import load_config

    harness = get_adapter(adapter)
    event = harness.parse_stop(payload)
    vault_root = resolve_vault_root_from_candidates(
        event.vault_candidates,
        explicit_vault=explicit_vault,
    )
    if vault_root is not None:
        cfg = load_config(vault_root)
        _bootstrap_search_index_if_missing(cfg)
        if cfg.hooks.stream_trace:
            record_stop_event(
                cfg,
                event,
                adapter_label=adapter,
                now=now,
                device_slug=device_slug,
                touched_paths=_extract_payload_touched_paths(payload),
            )
        block_reason = evaluate_stop_checkpoint_gate(
            cfg,
            event,
            adapter_label=adapter,
            now=now,
            bridged=bridged,
        )
        if block_reason:
            # A blocked Stop keeps the session running, so it is not closed yet.
            return harness.format_stop_block(block_reason)
        if not bridged:
            _record_session_event_safe(cfg, event.session_id, adapter=adapter, event="stop", now=now)
    return {}


def build_pre_compact_reminder(
    config: VaultConfig,
    *,
    session_id: str = "",
    adapter: str = "manual",
    trigger: str = "",
    bridged_project: str | None = None,
) -> str:
    """Build the non-blocking `PreCompact` persistence reminder (paths resolved from config).

    `bridged_project` (external repository session) names the project and adds an explicit
    `--vault` to every suggested `metis` command.
    """
    root = config.vault_root.resolve()

    def _rel(path: Path) -> str:
        try:
            return rel_posix(path, root)
        except (OSError, ValueError):
            return path.name

    handoff_rel = _rel(config.handoff_file)
    clean_sid = sanitize_session_id(session_id)
    short_id = _DEVICE_SLUG_RE.sub("", clean_sid)[:8] or "<session_id[:8]>"
    sess_arg = clean_sid or "<session_id>"
    harness_arg = _DEVICE_SLUG_RE.sub("", adapter or "")[:32] or "manual"
    trigger_label = _DEVICE_SLUG_RE.sub("", trigger or "")[:16]
    protected = tuple(config.protected_files)
    handoff_protected = any(
        p.resolve() == config.handoff_file.resolve() for p in config.protected_file_paths
    )

    lines = [
        "# Metis Pre-Compact Reminder",
        (
            f"Context compaction is starting{f' (trigger: {trigger_label})' if trigger_label else ''}. "
            "Keep in the compaction summary: unsaved key decisions, active threads, open questions, "
            "and the vault files changed in this session."
        ),
        "Before continuing after compaction, persist anything not yet saved:",
    ]
    vault_arg = ""
    if bridged_project is not None:
        vault_root_text = str(root)
        vault_arg = f' --vault "{vault_root_text}"'
        slug = sanitize_project_slug(bridged_project)
        project_label = f" for project `{slug}`" if slug else ""
        lines.insert(
            1,
            f"Bridged session{project_label}: vault files live in `{vault_root_text}`, "
            "outside this repository.",
        )
    if handoff_protected:
        lines.append(
            f"- `{handoff_rel}` is a protected file: queue your session card update with "
            f'`metis proposals add{vault_arg} --target handoff --summary "..."` instead of editing it.'
        )
    else:
        lines.append(
            f"- Update only this session's card in `{handoff_rel}` "
            f"(`## YYYY-MM-DD HH:MM \u00b7 <label> \u00b7 {short_id}`); mark key choices with `**Decision:**`."
        )
    lines.append(
        f'- Record a checkpoint: `metis checkpoint{vault_arg} --session {sess_arg} --harness {harness_arg} '
        f'--summary "..." --ref <path>`.'
    )
    if protected:
        protected_md = ", ".join(f"`{rel}`" for rel in protected)
        lines.append(
            f"- Never edit protected files ({protected_md}) directly; queue changes with "
            f'`metis proposals add{vault_arg} --target <target> --summary "..."`.'
        )
    lines.append(
        "- If the user asked to stay off the record, skip all handoff, checkpoint, and memory writes."
    )
    return "\n".join(lines)


def handle_pre_compact(
    payload: dict[str, Any],
    *,
    adapter: str,
    explicit_vault: str | Path | None = None,
    now: datetime | None = None,
    project: str | None = None,
    bridged: bool = False,
) -> dict[str, Any] | str:
    """End-to-end `PreCompact` hook handler (raises `ValueError` on unknown adapter).

    `bridged=True` skips the session ledger and adds explicit `--vault` hints for
    external repository sessions.

    Never blocks compaction. Returns the adapter-formatted reminder (plain text for
    Claude Code, whose `PreCompact` stdout feeds the compaction summary), or an empty
    output when no vault is found or the compaction request is off the record.
    """
    from metis.config import load_config

    harness = get_adapter(adapter)
    event = harness.parse_pre_compact(payload)
    vault_root = resolve_vault_root_from_candidates(
        event.vault_candidates,
        explicit_vault=explicit_vault,
    )
    if vault_root is None:
        return harness.format_pre_compact("")
    cfg = load_config(vault_root)
    if not bridged:
        _record_session_event_safe(
            cfg,
            event.session_id,
            adapter=adapter,
            event="compact",
            now=now,
            transcript_path=event.transcript_path,
        )
    if _OFF_THE_RECORD_RE.search(event.custom_instructions or ""):
        return harness.format_pre_compact("")
    reminder = build_pre_compact_reminder(
        cfg,
        session_id=event.session_id,
        adapter=adapter,
        trigger=event.trigger,
        bridged_project=(project or "") if bridged else None,
    )
    return harness.format_pre_compact(reminder)


def install_hooks(
    vault_root: str | Path,
    *,
    adapters: tuple[str, ...] = INSTALLABLE_ADAPTERS,
    python_cmd: str | None = None,
) -> list[Path]:
    """Non-destructively install Metis hook configs into a vault directory."""
    root = Path(vault_root).expanduser().resolve()
    written: list[Path] = []

    for adapter in adapters:
        written.extend(
            install_adapter_config(
                adapter,
                root,
                python_cmd=python_cmd,
            )
        )

    return written


def _probe_python_imports_metis(python_cmd: str, *, cwd: Path) -> str | None:
    """Verify `python_cmd` can import `metis`; return a non-fatal warning string if not."""
    repo_root = Path(__file__).resolve().parent.parent
    install_hint = f"pip install -e {repo_root}"
    cleaned = python_cmd.strip()
    if not cleaned:
        return (
            f"Configured Python command {python_cmd!r} is empty. "
            f"Install Metis with: {install_hint}"
        )

    is_direct_exec = False
    try:
        is_direct_exec = Path(cleaned).is_file() or bool(shutil.which(cleaned))
    except (OSError, ValueError):
        is_direct_exec = False

    if is_direct_exec:
        argv = [cleaned]
    else:
        if "\x00" in cleaned:
            return (
                f"Configured Python command {python_cmd!r} contains invalid NUL bytes. "
                f"Install Metis with: {install_hint}"
            )
        try:
            raw_parts = shlex.split(cleaned, posix=(sys.platform != "win32"))
        except ValueError as exc:
            return (
                f"Configured Python command {python_cmd!r} could not be parsed ({exc}). "
                f"Install Metis with: {install_hint}"
            )
        argv = [part.strip("\"'") for part in raw_parts if part.strip("\"'")]
        if not argv:
            return (
                f"Configured Python command {python_cmd!r} is empty. "
                f"Install Metis with: {install_hint}"
            )

    try:
        proc = subprocess.run(
            # `-P` matches the generated hook commands: a `metis/` folder in `cwd` must not pass.
            [*argv, "-P", "-c", "import metis"],
            cwd=str(cwd) if cwd.is_dir() else None,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            f"Python command {python_cmd!r} could not run 'import metis' ({exc}). "
            f"Install Metis for that interpreter with: {install_hint}"
        )

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        return (
            f"Python command {python_cmd!r} cannot import 'metis' ({detail}). "
            f"Install Metis for that interpreter with: {install_hint}"
        )
    return None


def setup_vault_hooks(
    vault_root: str | Path,
    *,
    adapters: tuple[str, ...] = INSTALLABLE_ADAPTERS,
    python_cmd: str | None = None,
    sync_index: bool = True,
    require_config: bool = False,
) -> dict[str, Any]:
    """Configure harness hooks, warm the FTS5 index, and verify Python integration."""
    from metis.config import load_config

    cfg = load_config(vault_root, require_file=require_config)
    adapters_tuple = tuple(dict.fromkeys(adapters))
    resolved_py = (
        python_cmd.strip()
        if isinstance(python_cmd, str) and python_cmd.strip()
        else default_python_command()
    )

    written = install_hooks(
        cfg.vault_root,
        adapters=adapters_tuple,
        python_cmd=resolved_py,
    )

    events_by_adapter: dict[str, list[str]] = {
        adapter: get_adapter_events(adapter) for adapter in adapters_tuple
    }

    warnings: list[str] = []
    index_stats = None
    if sync_index:
        try:
            index_stats = index_vault(cfg)
        except (PermissionError, OSError, sqlite3.Error) as exc:
            warnings.append(
                f"Could not build search index at {cfg.search_db_path} ({exc}). "
                f"The index will auto-build on the next SessionStart hook, or run "
                f"'metis index --vault {cfg.vault_root}' from your terminal."
            )

    if not cfg.config_path.is_file():
        warnings.append(
            f"No config.toml found in {cfg.vault_root}. "
            f"Run 'metis init --vault {cfg.vault_root}' so hooks can auto-discover this vault."
        )
    probe_warning = _probe_python_imports_metis(resolved_py, cwd=cfg.vault_root)
    if probe_warning:
        warnings.append(probe_warning)

    return {
        "vault_root": str(cfg.vault_root),
        "config_path": str(cfg.config_path),
        "config_exists": cfg.config_path.is_file(),
        "python_cmd": format_python_command_for_shell(resolved_py),
        "installed": [str(p) for p in written],
        "events": events_by_adapter,
        "index_stats": index_stats.to_dict() if index_stats is not None else None,
        "warnings": warnings,
    }
