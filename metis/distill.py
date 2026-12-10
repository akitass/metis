"""On-demand `distill` / `compile` engine for Metis (v0.1, zero API keys).

Prepares a privacy-filtered, token-budgeted distillation bundle from pending
`inbox` notes and new/modified `stream` logs so the user's existing CLI agent
harness can synthesize them into `wiki/` and `mind/memory.md`.

Design invariants:
- Pure Python 3 stdlib; zero external API calls or background daemons.
- Cursor state (`distill-state.json`) lives strictly OUTSIDE the vault.
- Strictly honors `PrivacyGuard`: `private/` and `visibility: private` notes
  are never collected or tracked.
- Hard write boundary: automated distillation MUST NOT write directly to
  `mind/profile.md` or `mind/decisions.md`; updates are queued as `- [ ]`
  items in `mind/proposals.md` for explicit user approval.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from metis._io import atomic_write_text
from metis.config import VaultConfig
from metis.frontmatter import parse_frontmatter
from metis.lint import _count_pending_proposals
from metis.privacy import PrivacyGuard
from metis.proposals import (
    RejectedProposalError,
    _find_rejected_section_span,
    find_matching_rejected_proposal,
    list_proposals,
    validate_proposal_quote,
)
from metis.search import estimate_tokens, truncate_to_tokens

DISTILL_STATE_FILENAME = "distill-state.json"
ALLOWED_PROPOSAL_TARGETS = ("profile", "decisions")


@dataclass(frozen=True)
class DistillSourceItem:
    """A single public `inbox` or `stream` note pending distillation."""

    category: str  # "inbox" or "stream"
    path: str
    sha256: str
    content: str
    estimated_tokens: int
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "path": self.path,
            "sha256": self.sha256,
            "content": self.content,
            "estimated_tokens": self.estimated_tokens,
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class DistillBundle:
    """Collected pending material and vault context for an on-demand distill run."""

    vault_root: str
    last_distilled_at: str | None
    max_tokens: int
    tokens_used: int
    truncated: bool
    items: tuple[DistillSourceItem, ...]
    skipped_unchanged: int
    existing_wiki_index: str
    existing_memory: str
    existing_state: str
    pending_proposals_count: int

    @property
    def inbox_count(self) -> int:
        return sum(1 for item in self.items if item.category == "inbox")

    @property
    def stream_count(self) -> int:
        return sum(1 for item in self.items if item.category == "stream")

    @property
    def has_work(self) -> bool:
        return bool(self.items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vault_root": self.vault_root,
            "last_distilled_at": self.last_distilled_at,
            "has_work": self.has_work,
            "inbox_count": self.inbox_count,
            "stream_count": self.stream_count,
            "skipped_unchanged": self.skipped_unchanged,
            "pending_proposals_count": self.pending_proposals_count,
            "max_tokens": self.max_tokens,
            "tokens_used": self.tokens_used,
            "truncated": self.truncated,
            "items": [item.to_dict() for item in self.items],
        }


def get_distill_state_path(config: VaultConfig) -> Path:
    """Return the out-of-vault path for the distill cursor file."""
    return config.runtime_state_dir / DISTILL_STATE_FILENAME


def _load_distill_state(config: VaultConfig) -> dict[str, Any]:
    path = get_distill_state_path(config)
    if not path.is_file():
        return {"last_distilled_at": None, "processed_hashes": {}}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"last_distilled_at": None, "processed_hashes": {}}
    if not isinstance(parsed, dict):
        return {"last_distilled_at": None, "processed_hashes": {}}
    hashes = parsed.get("processed_hashes")
    return {
        "last_distilled_at": parsed.get("last_distilled_at"),
        "processed_hashes": dict(hashes) if isinstance(hashes, dict) else {},
    }


def _rel_posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def is_protected_distill_target(config: VaultConfig, path: str | Path) -> bool:
    """Return True if `path` matches any configured protected file (`proposals.protected_files`).

    Automated distillation and default note writes must never overwrite these files
    directly; proposed changes must go through `mind/proposals.md`.
    """
    raw = Path(path)
    root = config.vault_root.resolve()
    candidate = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
    protected_paths = tuple(p.resolve() for p in config.protected_file_paths)
    if candidate in protected_paths:
        return True
    try:
        cand_rel = candidate.relative_to(root).as_posix().lower()
        protected_rels = {p.relative_to(root).as_posix().lower() for p in protected_paths}
        return cand_rel in protected_rels
    except (OSError, ValueError):
        return False


def _scan_public_sources(
    config: VaultConfig,
    guard: PrivacyGuard,
) -> list[tuple[str, str, str, str]]:
    """Return `(category, rel_path, sha256, body)` tuples for public inbox & stream notes."""
    root = config.vault_root.resolve()
    sources: list[tuple[str, str, str, str]] = []

    for category, directory in (("inbox", config.inbox_dir), ("stream", config.stream_dir)):
        if not directory.is_dir():
            continue
        for md_path in guard.iter_public_markdown(directory):
            text = guard.read_public_text(md_path)
            if text is None:
                continue
            rel = _rel_posix(md_path, root)
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            body = parse_frontmatter(text).body.strip()
            sources.append((category, rel, digest, body))

    return sources


def collect_distill_bundle(
    config: VaultConfig,
    *,
    include_all: bool = False,
    max_tokens: int | None = None,
) -> DistillBundle:
    """Collect pending public `inbox` and `stream` notes within a token budget."""
    budget = (
        max_tokens
        if max_tokens is not None
        else max(config.retrieval.max_tokens * 2, 4000)
    )
    if budget <= 0:
        raise ValueError("max_tokens must be a positive integer.")

    guard = PrivacyGuard(config)
    state = _load_distill_state(config)
    prev_hashes: dict[str, str] = state["processed_hashes"]

    all_sources = _scan_public_sources(config, guard)
    pending: list[tuple[str, str, str, str]] = []
    skipped_unchanged = 0

    for category, rel, digest, body in all_sources:
        if not include_all and prev_hashes.get(rel) == digest:
            skipped_unchanged += 1
            continue
        pending.append((category, rel, digest, body))

    items: list[DistillSourceItem] = []
    tokens_used = 0
    truncated_bundle = False

    for category, rel, digest, body in pending:
        header_cost = estimate_tokens(f"{category} {rel}")
        body_cost = estimate_tokens(body)
        total_cost = header_cost + body_cost
        remaining = budget - tokens_used

        if remaining <= header_cost:
            truncated_bundle = True
            break

        if total_cost > remaining:
            fitted, was_cut = truncate_to_tokens(body, remaining - header_cost)
            cost = header_cost + estimate_tokens(fitted)
            items.append(
                DistillSourceItem(
                    category=category,
                    path=rel,
                    sha256=digest,
                    content=fitted,
                    estimated_tokens=cost,
                    truncated=was_cut,
                )
            )
            tokens_used += cost
            truncated_bundle = True
            break

        items.append(
            DistillSourceItem(
                category=category,
                path=rel,
                sha256=digest,
                content=body,
                estimated_tokens=total_cost,
                truncated=False,
            )
        )
        tokens_used += total_cost

    def _safe_snapshot(path: Path, cap: int) -> str:
        if not path.is_file():
            return ""
        raw_text = guard.read_public_text(path)
        if raw_text is None:
            return ""
        body_text = parse_frontmatter(raw_text).body.strip()
        fitted_text, _ = truncate_to_tokens(body_text, cap)
        return fitted_text

    return DistillBundle(
        vault_root=str(config.vault_root.resolve()),
        last_distilled_at=state["last_distilled_at"],
        max_tokens=budget,
        tokens_used=tokens_used,
        truncated=truncated_bundle,
        items=tuple(items),
        skipped_unchanged=skipped_unchanged,
        existing_wiki_index=(
            _safe_snapshot(config.wiki_index_file, 600)
            if config.wiki_index_file is not None
            else ""
        ),
        existing_memory=_safe_snapshot(config.memory_file, 600),
        existing_state=_safe_snapshot(config.state_file, 400),
        pending_proposals_count=len(_count_pending_proposals(guard)),
    )


def mark_distilled(
    config: VaultConfig,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record current SHA-256 watermarks of public `inbox` and `stream` notes outside the vault."""
    guard = PrivacyGuard(config)
    sources = _scan_public_sources(config, guard)
    hashes = {rel: digest for _, rel, digest, _ in sources}
    ts = (now if now is not None else datetime.now(timezone.utc)).isoformat()

    payload = {
        "last_distilled_at": ts,
        "processed_hashes": hashes,
    }
    state_path = get_distill_state_path(config)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return {
        "state_path": str(state_path),
        "last_distilled_at": ts,
        "tracked_files": len(hashes),
    }


def _resolve_append_proposal_target(config: VaultConfig, target: str) -> tuple[str, Path]:
    """Validate and resolve a proposal target against configured `protected_files`."""
    if not isinstance(target, str) or not target.strip():
        raise ValueError("Proposal target must be a non-empty string.")

    cleaned = target.strip().replace("\\", "/")
    lowered = cleaned.lower()
    named_map = {
        "profile": config.profile_file,
        "decisions": config.decisions_file,
        "memory": config.memory_file,
        "state": config.state_file,
        "rules": config.rules_file,
        "handoff": config.handoff_file,
    }
    if lowered in named_map:
        resolved = named_map[lowered]
        display_target = lowered
    else:
        if any(ch in target for ch in ("\x00", "\r", "\n", ":")):
            raise ValueError(f"Proposal target contains invalid characters: {target!r}")
        candidate = Path(cleaned)
        if candidate.is_absolute() or cleaned.startswith("/") or bool(candidate.anchor):
            raise ValueError(f"Proposal target must be vault-relative, got: {target!r}")
        if ".." in candidate.parts:
            raise ValueError(f"Proposal target must not contain '..': {target!r}")
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        parts = [part for part in cleaned.split("/") if part]
        if not parts or not parts[-1].lower().endswith(".md"):
            raise ValueError(
                f"Proposal target must be a protected mind shorthand or vault-relative '.md' path, got: {target!r}"
            )
        for part in parts:
            if part.startswith("."):
                raise ValueError(f"Proposal target cannot point inside hidden paths: {target!r}")
            if part.endswith((".", " ")):
                raise ValueError(f"Proposal target contains invalid trailing dot/space: {target!r}")
        resolved = config.resolve_vault_path(cleaned)
        display_target = _rel_posix(resolved, config.vault_root)

    if resolved.resolve() == config.proposals_file.resolve():
        raise ValueError("Proposal target cannot be the proposals file itself.")

    guard = PrivacyGuard(config)
    if guard.is_private_path(resolved) or guard.is_hidden_path(resolved):
        raise ValueError(f"Proposal target resolves inside a private or hidden path: {target!r}")
    if resolved.exists() or resolved.is_symlink():
        if resolved.is_dir():
            raise ValueError(f"Proposal target points to a directory: {target!r}")
        if guard.is_private_file(resolved):
            raise ValueError(f"Proposal target is private or unreadable: {target!r}")

    if not is_protected_distill_target(config, resolved):
        configured = ", ".join(config.protected_files) if config.protected_files else "(none)"
        raise ValueError(
            f"Proposal target {target!r} is not in configured protected_files ({configured})."
        )

    return display_target, resolved


def append_proposal(
    config: VaultConfig,
    *,
    target: str,
    summary: str,
    rationale: str = "",
    source: str = "",
    quote: str = "",
    now: datetime | None = None,
) -> Path:
    """Append a user-approval `- [ ]` proposal into `mind/proposals.md`.

    Enforces:
    - Distillation write boundary for configured protected files (`profile` / `decisions` by default).
    - Fail-closed secret rejection on optional verbatim `--quote`.
    - Duplicate/re-generation guard against previously rejected proposals.
    """
    display_target, _ = _resolve_append_proposal_target(config, target)

    cleaned_summary = " ".join(summary.strip().split())
    if not cleaned_summary:
        raise ValueError("Proposal summary must be a non-empty string.")

    cleaned_quote = validate_proposal_quote(quote)

    proposals_path = config.proposals_file
    guard = PrivacyGuard(config)
    if guard.is_private_path(proposals_path):
        raise ValueError("Configured proposals file resolves inside a private path.")
    if proposals_path.exists() or proposals_path.is_symlink():
        if proposals_path.is_dir():
            raise ValueError("Configured proposals path is a directory, expected Markdown file.")
        if guard.is_private_file(proposals_path):
            raise ValueError("Configured proposals file is private or unreadable.")

    existing_rejected = find_matching_rejected_proposal(
        config,
        target=display_target,
        summary=cleaned_summary,
    )
    if existing_rejected is not None:
        when = existing_rejected.rejected_at or "unknown"
        why = existing_rejected.rejected_reason or "no reason given"
        raise RejectedProposalError(
            f"Proposal matches previously rejected proposal {existing_rejected.id} "
            f"(rejected_at={when}; reason={why}); refusing to re-propose.",
            existing_id=existing_rejected.id,
            rejected_at=existing_rejected.rejected_at,
            rejected_reason=existing_rejected.rejected_reason,
        )

    proposals_path.parent.mkdir(parents=True, exist_ok=True)
    ts = (now if now is not None else datetime.now(timezone.utc)).strftime("%Y-%m-%d")

    meta_bits: list[str] = [ts]
    if rationale.strip():
        meta_bits.append(f"rationale: {' '.join(rationale.strip().split())}")
    if source.strip():
        meta_bits.append(f"source: {' '.join(source.strip().split())}")
    if cleaned_quote:
        meta_bits.append(f"quote: {json.dumps(cleaned_quote, ensure_ascii=False)}")
    meta_suffix = f" _({'; '.join(meta_bits)})_"

    line = f"- [ ] `[{display_target}]` {cleaned_summary}{meta_suffix}"

    if not proposals_path.exists() or proposals_path.stat().st_size == 0:
        atomic_write_text(proposals_path, f"# Pending Proposals\n\n{line}\n")
        return proposals_path

    raw_existing = proposals_path.read_text(encoding="utf-8")
    normalized = raw_existing.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]

    rejected_span = _find_rejected_section_span(lines)
    if rejected_span is not None:
        heading_idx, _ = rejected_span
        insert_at = heading_idx
        while insert_at > 0 and not lines[insert_at - 1].strip():
            insert_at -= 1
        new_lines = [*lines[:insert_at], line, "", *lines[heading_idx:]]
        atomic_write_text(proposals_path, "\n".join(new_lines).rstrip("\n") + "\n")
    else:
        base = normalized.rstrip("\n")
        atomic_write_text(proposals_path, f"{base}\n{line}\n")

    return proposals_path


def render_distill_prompt(bundle: DistillBundle, config: VaultConfig) -> str:
    """Render a thin, English distillation packet for any CLI agent harness."""
    root = config.vault_root.resolve()
    wiki_rel = _rel_posix(config.wiki_dir, root)
    wiki_index_rel = (
        _rel_posix(config.wiki_index_file, root)
        if config.wiki_index_file is not None
        else ""
    )
    memory_rel = _rel_posix(config.memory_file, root)
    state_rel = _rel_posix(config.state_file, root)
    archive_rel = _rel_posix(config.archive_dir, root)
    proposals_rel = _rel_posix(config.proposals_file, root)
    protected_list = config.protected_files

    allowed_targets = [
        f"`{wiki_rel}/` pages + `{wiki_index_rel}`" if wiki_index_rel else f"`{wiki_rel}/` pages"
    ]
    if not is_protected_distill_target(config, config.memory_file):
        allowed_targets.append(f"concise `{memory_rel}`")
    if not is_protected_distill_target(config, config.state_file):
        allowed_targets.append(f"`{state_rel}`")
    allowed_writes_str = ", ".join(allowed_targets)

    if protected_list:
        protected_md = ", ".join(f"`{rel}`" for rel in protected_list)
        write_boundary_line = (
            f"- **Write boundary:** NEVER edit protected files ({protected_md}) directly. "
            f"Queue any proposed updates as `- [ ]` items in `{proposals_rel}` "
            "(or run `metis distill propose --target <target> --summary ...`)."
        )
    else:
        write_boundary_line = (
            f"- **Write boundary:** No `protected_files` are configured; "
            f"you may still queue uncertain updates in `{proposals_rel}`."
        )

    lines = [
        f"# Metis Distill Packet — {config.vault_name}",
        "",
        "## Rules (Invariants)",
        f"- Write note bodies in the vault's natural language (`{config.language}`); keep system/file names English.",
        f"- Allowed writes: {allowed_writes_str}.",
        f"- Never permanently delete user notes; move processed inbox items to `{archive_rel}/`.",
        write_boundary_line,
        "- **Privacy boundary:** Never read, reference, or copy anything from private paths or `visibility: private` notes.",
        "- After distilling, run `metis distill mark-done`, `metis index`, and `metis doctor`.",
        "",
        "## Queue Summary",
        f"- Pending sources: {bundle.inbox_count} inbox, {bundle.stream_count} stream "
        f"(unchanged skipped: {bundle.skipped_unchanged}, tokens: {bundle.tokens_used}/{bundle.max_tokens}"
        f"{', truncated' if bundle.truncated else ''})",
        f"- Last distilled: {bundle.last_distilled_at or 'never'}",
        f"- Proposals awaiting user approval: {bundle.pending_proposals_count}",
    ]

    if bundle.existing_wiki_index and wiki_index_rel:
        lines.extend(["", f"## Current `{wiki_index_rel}`", bundle.existing_wiki_index])
    if bundle.existing_memory:
        lines.extend(["", f"## Current `{memory_rel}`", bundle.existing_memory])
    if bundle.existing_state:
        lines.extend(["", f"## Current `{state_rel}`", bundle.existing_state])

    try:
        rejected_items = list_proposals(config, status="rejected")
    except ValueError:
        rejected_items = []
    if rejected_items:
        lines.extend(["", "## Previously Rejected Proposals (Do Not Re-Propose)"])
        for rej in rejected_items[:20]:
            reason_part = f" — reason: {rej.rejected_reason}" if rej.rejected_reason else ""
            lines.append(f"- `[{rej.target or 'untargeted'}]` {rej.summary}{reason_part}")

    if not bundle.items:
        lines.extend(["", "## Pending Material", "No new or modified inbox/stream notes since last distill."])
        return "\n".join(lines)

    lines.extend(["", "## Pending Material"])
    for item in bundle.items:
        trunc_note = " [truncated]" if item.truncated else ""
        lines.append(f"\n### [{item.category}] `{item.path}`{trunc_note}")
        lines.append(item.content or "_(empty)_")

    return "\n".join(lines)
