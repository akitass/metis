"""User-approval workflow for queued proposals in `mind/proposals.md`.

Design invariants:
- Pure Python 3.11+ standard library only; cross-platform UTF-8 (`newline="\n"`).
- Config-driven paths: resolves `proposals`, `profile`, `decisions`, `memory`,
  `state`, and explicit vault-relative `.md` paths via `VaultConfig`.
- Fail-closed privacy & path safety: rejects private paths, `visibility: private`
  targets, absolute paths, `..` traversal, and symlinks escaping the vault.
- Crash-safe & idempotent: target files are updated atomically FIRST (`os.replace`)
  with a hidden `<!-- metis-proposal:<id> -->` marker, verified, and ONLY THEN
  is the single matching line in `proposals.md` updated in place.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from metis._io import atomic_write_text, fence_line_mask, rel_posix, split_frontmatter_lines
from metis.config import ConfigError, VaultConfig
from metis.privacy import PrivacyGuard

VALID_PROPOSAL_STATUSES = ("pending", "approved", "rejected", "all")
REJECTED_SECTION_HEADING = "## Rejected"

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TASK_LINE_RE = re.compile(r"^(\s*)([-*])\s+\[([ xX-])\]\s+(.+?)\s*$")
_PENDING_LINE_RE = re.compile(r"^(\s*)[-*]\s+\[\s\]\s+(.*)$")
_ACTION_TAG_RE = re.compile(r"\s+_\[(approved|rejected):([^\]]*)\]_?$", re.IGNORECASE)
_TARGET_PREFIX_RE = re.compile(r"^(?:`\[([^\[\]`]+)\]`|\[([^\[\]]+)\])\s+(.+)$")
_DATE_META_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\s*;\s*(.*))?$")
_META_KEY_HINT_RE = re.compile(r"(?:^|;\s*)(?:rationale|source|quote)\s*:", re.IGNORECASE)
_META_SPLIT_RE = re.compile(r"\s*;\s*(?=(?:rationale|source|quote)\s*:)", re.IGNORECASE)
_REJECTED_PAYLOAD_RE = re.compile(r"^([^;]+?)(?:\s*;\s*reason\s*:\s*(.*))?$", re.IGNORECASE)
_REJECTED_HEADING_RE = re.compile(r"^##\s+rejected\s*$", re.IGNORECASE)
_H2_HEADING_RE = re.compile(r"^##\s+")
_NORM_NONWORD_RE = re.compile(r"[^\w]+", re.UNICODE)
_NAMED_TARGETS = ("profile", "decisions", "memory", "state", "rules", "handoff")


class RejectedProposalError(ValueError):
    """Raised when a new proposal duplicates a previously rejected proposal."""

    def __init__(self, message: str, *, existing_id: str = "", rejected_at: str = "", rejected_reason: str = "") -> None:
        self.existing_id = existing_id
        self.rejected_at = rejected_at
        self.rejected_reason = rejected_reason
        super().__init__(message)


@dataclass(frozen=True)
class Proposal:
    """A single parsed proposal line from `mind/proposals.md`."""

    id: str
    pending_index: int | None
    status: str  # "pending", "approved", or "rejected"
    target: str
    summary: str
    rationale: str
    source: str
    created_date: str
    line_no: int
    raw_line: str
    quote: str = ""
    rejected_at: str = ""
    rejected_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "pending_index": self.pending_index,
            "status": self.status,
            "target": self.target,
            "summary": self.summary,
            "rationale": self.rationale,
            "source": self.source,
            "quote": self.quote,
            "created_date": self.created_date,
            "rejected_at": self.rejected_at,
            "rejected_reason": self.rejected_reason,
            "line_no": self.line_no,
            "raw_line": self.raw_line,
        }


@dataclass(frozen=True)
class ProposalActionResult:
    """Result of approving or rejecting a single proposal."""

    proposal: Proposal
    action: str  # "approve" or "reject"
    target_file: str | None
    proposals_file: str
    already_processed: bool = False
    target_updated: bool = False
    proposals_updated: bool = False
    reason: str = ""
    rejected_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "proposal": self.proposal.to_dict(),
            "target_file": self.target_file,
            "proposals_file": self.proposals_file,
            "already_processed": self.already_processed,
            "target_updated": self.target_updated,
            "proposals_updated": self.proposals_updated,
            "reason": self.reason,
            "rejected_reason": self.reason,
            "rejected_at": self.rejected_at,
        }


def _assert_proposals_file_public(config: VaultConfig, guard: PrivacyGuard) -> Path:
    proposals_path = config.proposals_file
    if guard.is_private_path(proposals_path):
        raise ValueError("Configured proposals file resolves inside a private path.")
    if proposals_path.exists() or proposals_path.is_symlink():
        if proposals_path.is_dir():
            raise ValueError("Configured proposals path is a directory, expected Markdown file.")
        if guard.is_private_file(proposals_path):
            raise ValueError("Configured proposals file is private or unreadable.")
    return proposals_path


def _mask_non_proposal_regions(lines: list[str]) -> list[str]:
    """Mask frontmatter, HTML comments, and fenced code blocks keeping exact line numbers."""
    masked = list(lines)

    fm_lines, _, fm_closed = split_frontmatter_lines(masked)
    if fm_lines and fm_closed:
        for idx in range(len(fm_lines)):
            masked[idx] = ""

    # Strip HTML comments FIRST so unclosed fences inside `<!-- ... -->` cannot hide later items.
    def _keep_newlines(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    comment_masked = _HTML_COMMENT_RE.sub(_keep_newlines, "\n".join(masked)).split("\n")

    fenced = fence_line_mask(comment_masked)
    for idx, is_fenced in enumerate(fenced):
        if is_fenced:
            comment_masked[idx] = ""

    return comment_masked


def normalize_proposal_summary(text: str) -> str:
    """Normalize a proposal summary for duplicate / rejected-memory matching."""
    if not isinstance(text, str):
        return ""
    return _NORM_NONWORD_RE.sub(" ", text.casefold()).strip()


def canonical_proposal_target(config: VaultConfig, target: str) -> str:
    """Normalize a proposal target (shorthand or relative path) to a canonical lowercase key."""
    cleaned = (target or "").strip().replace("\\", "/")
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    root = config.vault_root.resolve()
    named_map = {
        "profile": config.profile_file,
        "decisions": config.decisions_file,
        "memory": config.memory_file,
        "state": config.state_file,
        "rules": config.rules_file,
        "handoff": config.handoff_file,
    }
    if lowered in named_map:
        try:
            return rel_posix(named_map[lowered], root).lower()
        except ValueError:
            return lowered
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/").lower()


def validate_proposal_quote(quote: str) -> str:
    """Validate and normalize an optional verbatim user quote (fail-closed on secrets)."""
    if not quote:
        return ""
    if not isinstance(quote, str):
        raise ValueError("Proposal quote must be a string.")
    if "\x00" in quote:
        raise ValueError("Proposal quote contains invalid NUL characters.")
    from metis.checkpoints import redact_secrets

    if redact_secrets(quote)[1] > 0:
        raise ValueError(
            "Proposal quote appears to contain a secret or credential and was rejected (fail-closed)."
        )
    cleaned = " ".join(quote.strip().split())
    if not cleaned:
        return ""
    if redact_secrets(cleaned)[1] > 0:
        raise ValueError(
            "Proposal quote appears to contain a secret or credential and was rejected (fail-closed)."
        )
    return cleaned


def _unquote_meta_value(raw: str) -> str:
    stripped = raw.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            decoded = json.loads(stripped)
            if isinstance(decoded, str):
                return decoded
        except (json.JSONDecodeError, ValueError):
            return stripped[1:-1]
    return stripped


def _extract_distill_metadata(body: str) -> tuple[str, str, str, str, str]:
    """Extract `(core_body, created_date, rationale, source, quote)` from proposal body."""
    cleaned = body.strip()
    if not cleaned.endswith(")_"):
        return cleaned, "", "", "", ""

    # Scan ` _(` occurrences from left-to-right/right-to-left to find the outermost valid metadata block
    # (so an embedded ` _(` inside a quoted string never breaks parsing).
    search_end = len(cleaned)
    chosen_idx = -1
    chosen_inner = ""
    chosen_date_match: re.Match[str] | None = None
    while True:
        idx = cleaned.rfind(" _(", 0, search_end)
        if idx == -1:
            break
        inner = cleaned[idx + 3 : -2].strip()
        date_match = _DATE_META_RE.match(inner)
        if date_match or _META_KEY_HINT_RE.search(inner):
            chosen_idx = idx
            chosen_inner = inner
            chosen_date_match = date_match
            break
        search_end = idx

    if chosen_idx == -1:
        return cleaned, "", "", "", ""

    core_body = cleaned[:chosen_idx].strip()
    created_date = ""
    rest_meta = chosen_inner
    if chosen_date_match:
        created_date = chosen_date_match.group(1)
        rest_meta = (chosen_date_match.group(2) or "").strip()

    rationale = ""
    source = ""
    quote = ""
    if rest_meta:
        for part in _META_SPLIT_RE.split(rest_meta):
            piece = part.strip()
            if not piece:
                continue
            lowered = piece.lower()
            if lowered.startswith("rationale:"):
                rationale = piece.split(":", 1)[1].strip()
            elif lowered.startswith("source:"):
                source = piece.split(":", 1)[1].strip()
            elif lowered.startswith("quote:"):
                quote = _unquote_meta_value(piece.split(":", 1)[1])

    return core_body, created_date, rationale, source, quote


def _parse_rejected_action_payload(payload: str) -> tuple[str, str]:
    """Extract `(rejected_at, rejected_reason)` from `_[rejected: ...]_` payload."""
    cleaned = (payload or "").strip()
    if not cleaned:
        return "", ""
    match = _REJECTED_PAYLOAD_RE.match(cleaned)
    if not match:
        return cleaned, ""
    rejected_at = match.group(1).strip()
    rejected_reason = (match.group(2) or "").strip()
    return rejected_at, rejected_reason


def _parse_target_and_summary(core_body: str) -> tuple[str, str]:
    match = _TARGET_PREFIX_RE.match(core_body.strip())
    if not match:
        return "", " ".join(core_body.strip().split())

    raw_target = (match.group(1) or match.group(2) or "").strip()
    summary = " ".join(match.group(3).strip().split())
    if raw_target.lower() in _NAMED_TARGETS:
        target = raw_target.lower()
    else:
        target = raw_target.replace("\\", "/")
    return target, summary


def _compute_proposal_id(target: str, summary: str, seen_ids: set[str]) -> str:
    norm_target = target.strip().replace("\\", "/").lower()
    norm_summary = " ".join(summary.strip().split())
    base_bytes = f"{norm_target}\n{norm_summary}".encode("utf-8")
    candidate = f"p-{hashlib.sha256(base_bytes).hexdigest()[:8]}"
    if candidate not in seen_ids:
        seen_ids.add(candidate)
        return candidate

    occ = 2
    while True:
        occ_bytes = f"{norm_target}\n{norm_summary}\n#{occ}".encode("utf-8")
        disambiguated = f"p-{hashlib.sha256(occ_bytes).hexdigest()[:8]}"
        if disambiguated not in seen_ids:
            seen_ids.add(disambiguated)
            return disambiguated
        occ += 1


def _parse_proposals_text(raw_text: str) -> list[Proposal]:
    normalized = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.split("\n")
    masked_lines = _mask_non_proposal_regions(raw_lines)

    proposals: list[Proposal] = []
    seen_ids: set[str] = set()
    pending_counter = 0

    for idx, masked_line in enumerate(masked_lines):
        match = _TASK_LINE_RE.match(masked_line)
        if not match or not _TASK_LINE_RE.match(raw_lines[idx]):
            continue

        marker = match.group(3)
        body = match.group(4).strip()

        action_kind: str | None = None
        action_payload = ""
        action_match = _ACTION_TAG_RE.search(body)
        if action_match:
            action_kind = action_match.group(1).lower()
            action_payload = action_match.group(2).strip()
            body = body[: action_match.start()].strip()

        if marker == "-":
            status = "rejected"
        elif marker.lower() == "x":
            status = "approved"
        elif action_kind == "rejected":
            status = "rejected"
        elif action_kind == "approved":
            status = "approved"
        else:
            status = "pending"

        rejected_at = ""
        rejected_reason = ""
        if status == "rejected" and action_kind == "rejected":
            rejected_at, rejected_reason = _parse_rejected_action_payload(action_payload)

        core_body, created_date, rationale, source, quote = _extract_distill_metadata(body)
        target, summary = _parse_target_and_summary(core_body)
        if not summary:
            continue

        proposal_id = _compute_proposal_id(target, summary, seen_ids)
        if status == "pending":
            pending_counter += 1
            pending_idx: int | None = pending_counter
        else:
            pending_idx = None

        proposals.append(
            Proposal(
                id=proposal_id,
                pending_index=pending_idx,
                status=status,
                target=target,
                summary=summary,
                rationale=rationale,
                source=source,
                created_date=created_date,
                line_no=idx + 1,
                raw_line=raw_lines[idx],
                quote=quote,
                rejected_at=rejected_at,
                rejected_reason=rejected_reason,
            )
        )

    return proposals


def find_matching_rejected_proposal(
    config: VaultConfig,
    *,
    target: str,
    summary: str,
) -> Proposal | None:
    """Return an existing rejected proposal matching normalized `(target, summary)`, or None."""
    norm_summary = normalize_proposal_summary(summary)
    if not norm_summary:
        return None
    norm_target = canonical_proposal_target(config, target)

    guard = PrivacyGuard(config)
    proposals_path = _assert_proposals_file_public(config, guard)
    if not proposals_path.exists():
        return None

    raw_text = proposals_path.read_text(encoding="utf-8")
    for item in _parse_proposals_text(raw_text):
        if item.status != "rejected":
            continue
        if normalize_proposal_summary(item.summary) != norm_summary:
            continue
        item_target = canonical_proposal_target(config, item.target)
        if not norm_target or not item_target or item_target == norm_target:
            return item
    return None


def list_proposals(config: VaultConfig, *, status: str = "pending") -> list[Proposal]:
    """List parsed proposals filtered by `status` (`pending|approved|rejected|all`)."""
    normalized_status = status.strip().lower()
    if normalized_status not in VALID_PROPOSAL_STATUSES:
        raise ValueError(
            f"Invalid proposal status {status!r}; expected one of {VALID_PROPOSAL_STATUSES}."
        )

    guard = PrivacyGuard(config)
    proposals_path = _assert_proposals_file_public(config, guard)
    if not proposals_path.exists():
        return []

    raw_text = proposals_path.read_text(encoding="utf-8")
    all_proposals = _parse_proposals_text(raw_text)
    if normalized_status == "all":
        return all_proposals
    return [item for item in all_proposals if item.status == normalized_status]


def resolve_proposal_target(config: VaultConfig, target: str) -> Path:
    """Resolve and strictly validate a proposal destination Markdown file path."""
    if not isinstance(target, str) or not target.strip():
        raise ValueError("Proposal target must be a non-empty string.")

    cleaned = target.strip().replace("\\", "/")
    lowered = cleaned.lower()
    guard = PrivacyGuard(config)

    if lowered == "profile":
        target_path = config.profile_file
    elif lowered == "decisions":
        target_path = config.decisions_file
    elif lowered == "memory":
        target_path = config.memory_file
    elif lowered == "state":
        target_path = config.state_file
    elif lowered == "rules":
        target_path = config.rules_file
    elif lowered == "handoff":
        target_path = config.handoff_file
    else:
        candidate = Path(cleaned)
        if candidate.is_absolute() or cleaned.startswith("/") or bool(candidate.anchor):
            raise ValueError(f"Proposal target must be vault-relative, got: {target!r}")
        if ".." in candidate.parts:
            raise ValueError(f"Proposal target must not contain '..': {target!r}")
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if not cleaned or not cleaned.lower().endswith(".md"):
            raise ValueError(
                f"Unknown proposal target {target!r}; expected 'profile', 'decisions', "
                "'memory', 'state', 'rules', 'handoff', or a vault-relative '.md' path."
            )
        if any(part.startswith(".") for part in Path(cleaned).parts):
            raise ValueError(f"Proposal target cannot point inside hidden paths: {target!r}")
        try:
            target_path = config.resolve_vault_path(cleaned)
        except ConfigError as exc:
            raise ValueError(str(exc)) from exc

    if guard.is_private_path(target_path):
        raise ValueError(f"Proposal target resolves inside a private path: {target!r}")
    if guard.is_hidden_path(target_path):
        raise ValueError(f"Proposal target resolves inside a hidden path: {target!r}")

    if target_path.exists() or target_path.is_symlink():
        if target_path.is_dir():
            raise ValueError(f"Proposal target points to a directory: {target!r}")
        if guard.is_private_file(target_path):
            raise ValueError(f"Proposal target is private or unreadable: {target!r}")

    if target_path.resolve() == config.proposals_file.resolve():
        raise ValueError("Proposal target cannot be the proposals file itself.")

    return target_path


def _format_source_attribution(
    config: VaultConfig,
    guard: PrivacyGuard,
    source: str,
) -> str:
    if not source or not source.strip():
        return ""

    cleaned = source.strip().replace("\\", "/")
    # Strip optional Obsidian `#heading` or `#^block` fragment before checking path safety.
    path_part = cleaned.split("#", 1)[0].strip()
    while path_part.startswith("./"):
        path_part = path_part[2:]
    if not path_part:
        return ""

    candidate = Path(path_part)
    if candidate.is_absolute() or path_part.startswith("/") or bool(candidate.anchor):
        return ""
    if ".." in candidate.parts or any(part.startswith(".") for part in candidate.parts):
        return ""

    try:
        resolved = config.resolve_vault_path(path_part)
    except ConfigError:
        return ""

    # Check both exact path and `.md` variant when extension was omitted.
    check_paths: list[Path] = [resolved]
    if not path_part.lower().endswith(".md"):
        try:
            check_paths.append(config.resolve_vault_path(f"{path_part}.md"))
        except ConfigError:
            pass

    for check in check_paths:
        if guard.is_private_path(check) or guard.is_hidden_path(check):
            return ""
        if check.exists() or check.is_symlink():
            if guard.is_private_file(check):
                return ""

    # Emit an Obsidian [[wikilink]] only when a public `.md` note exists at that path
    # so archived or non-existent sources never create broken links in `metis doctor`.
    md_target = resolved if path_part.lower().endswith(".md") else (
        check_paths[1] if len(check_paths) > 1 else None
    )
    if md_target is not None and md_target.is_file():
        link_stem = path_part[:-3] if path_part.lower().endswith(".md") else path_part
        return f"[[{link_stem}]]"
    return f"`{path_part}`"


def _default_heading_for_target(config: VaultConfig, target_path: Path) -> str:
    resolved = target_path.resolve()
    if resolved == config.profile_file.resolve():
        return "# User Profile"
    if resolved == config.decisions_file.resolve():
        return "# Decisions"
    if resolved == config.memory_file.resolve():
        return "# Long-Term Memory"
    if resolved == config.state_file.resolve():
        return "# Active State"
    if resolved == config.rules_file.resolve():
        return "# User Rules"
    if resolved == config.handoff_file.resolve():
        return "# Session Handoff"
    return f"# {target_path.stem}"


def _find_proposal(proposals: list[Proposal], identifier: str) -> Proposal:
    ident = str(identifier).strip()
    if not ident:
        raise ValueError("Proposal identifier must be a non-empty ID or pending index.")

    for item in proposals:
        if item.id == ident:
            return item

    if ident.isdigit():
        idx_val = int(ident)
        if idx_val >= 1:
            for item in proposals:
                if item.status == "pending" and item.pending_index == idx_val:
                    return item

    raise ValueError(f"Proposal not found: {identifier!r}")


def _update_single_proposal_line(
    proposals_text: str,
    *,
    line_no: int,
    new_prefix: str,
    suffix_tag: str,
) -> str:
    normalized = proposals_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    idx = line_no - 1
    if idx < 0 or idx >= len(lines):
        raise ValueError(f"Proposal line number {line_no} is out of range.")

    old_line = lines[idx]
    match = _PENDING_LINE_RE.match(old_line)
    if not match:
        raise ValueError(f"Line {line_no} is not an editable pending proposal item.")

    indent = match.group(1)
    original_body = match.group(2).rstrip()
    lines[idx] = f"{indent}{new_prefix} {original_body} {suffix_tag}"
    updated = "\n".join(lines)
    if not updated.endswith("\n"):
        updated += "\n"
    return updated


def _find_rejected_section_span(lines: list[str]) -> tuple[int, int] | None:
    """Return `(heading_idx, section_end_idx)` for an unfenced `## Rejected` section, or None."""
    masked = _mask_non_proposal_regions(lines)
    start_idx: int | None = None
    for idx, masked_line in enumerate(masked):
        if _REJECTED_HEADING_RE.match(masked_line.strip()):
            start_idx = idx
            break
    if start_idx is None:
        return None
    end_idx = len(lines)
    for idx in range(start_idx + 1, len(lines)):
        if _H2_HEADING_RE.match(masked[idx].strip()):
            end_idx = idx
            break
    return start_idx, end_idx


def _move_pending_line_to_rejected_section(
    proposals_text: str,
    *,
    line_no: int,
    suffix_tag: str,
) -> str:
    """Remove pending line `line_no` and append its `- [-]` record under `## Rejected`."""
    normalized = proposals_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    idx = line_no - 1
    if idx < 0 or idx >= len(lines):
        raise ValueError(f"Proposal line number {line_no} is out of range.")

    old_line = lines[idx]
    match = _PENDING_LINE_RE.match(old_line)
    if not match:
        raise ValueError(f"Line {line_no} is not an editable pending proposal item.")

    indent = match.group(1)
    original_body = match.group(2).rstrip()
    rejected_line = f"{indent}- [-] {original_body} {suffix_tag}"

    # Remove the original pending line cleanly without leaving extra blank runs.
    remaining = lines[:idx] + lines[idx + 1 :]
    if idx < len(remaining) and idx > 0 and not remaining[idx].strip() and not remaining[idx - 1].strip():
        remaining.pop(idx)

    span = _find_rejected_section_span(remaining)
    if span is not None:
        heading_idx, end_idx = span
        insert_at = end_idx
        while insert_at > heading_idx + 1 and not remaining[insert_at - 1].strip():
            insert_at -= 1
        if insert_at == heading_idx + 1:
            remaining[insert_at:insert_at] = ["", rejected_line]
        else:
            remaining.insert(insert_at, rejected_line)
    else:
        while remaining and not remaining[-1].strip():
            remaining.pop()
        if remaining:
            remaining.append("")
        remaining.extend([REJECTED_SECTION_HEADING, "", rejected_line])

    updated = "\n".join(remaining).rstrip("\n") + "\n"
    return updated


def approve_proposal(
    config: VaultConfig,
    identifier: str,
    *,
    now: datetime | None = None,
) -> ProposalActionResult:
    """Approve a pending proposal, apply it idempotently, and mark it `- [x]`."""
    guard = PrivacyGuard(config)
    proposals_path = _assert_proposals_file_public(config, guard)
    if not proposals_path.exists():
        raise ValueError(f"Proposal not found: {identifier!r}")

    proposals_text = proposals_path.read_text(encoding="utf-8")
    all_proposals = _parse_proposals_text(proposals_text)
    proposal = _find_proposal(all_proposals, identifier)

    if proposal.status == "rejected":
        raise ValueError(f"Cannot approve rejected proposal {proposal.id}.")

    target_path = resolve_proposal_target(config, proposal.target)

    if proposal.status == "approved":
        return ProposalActionResult(
            proposal=proposal,
            action="approve",
            target_file=str(target_path),
            proposals_file=str(proposals_path),
            already_processed=True,
            target_updated=False,
            proposals_updated=False,
        )

    ts = (now if now is not None else datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    source_attr = _format_source_attribution(config, guard, proposal.source)
    meta_parts = [f"approved: {ts}"]
    if proposal.rationale:
        meta_parts.append(f"rationale: {proposal.rationale}")
    if source_attr:
        meta_parts.append(f"source: {source_attr}")
    if proposal.quote:
        meta_parts.append(f"quote: {json.dumps(proposal.quote, ensure_ascii=False)}")

    marker = f"<!-- metis-proposal:{proposal.id} -->"
    entry_line = f"- {proposal.summary} _({'; '.join(meta_parts)})_ {marker}"

    existing_norm = ""
    if target_path.exists():
        existing_norm = (
            target_path.read_text(encoding="utf-8")
            .lstrip("\ufeff")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )

    target_updated = False
    if marker not in existing_norm and entry_line not in existing_norm.splitlines():
        base = existing_norm.rstrip("\n")
        if not base.strip():
            heading = _default_heading_for_target(config, target_path)
            new_target_text = f"{heading}\n\n{entry_line}\n"
        else:
            last_nonempty = next(
                (ln.strip() for ln in reversed(base.split("\n")) if ln.strip()),
                "",
            )
            sep = "\n\n" if last_nonempty.startswith(("#", "<!--")) else "\n"
            new_target_text = f"{base}{sep}{entry_line}\n"

        # Crash-safe write order: write and verify target file FIRST.
        atomic_write_text(target_path, new_target_text)
        written_target = target_path.read_text(encoding="utf-8")
        if marker not in written_target:
            raise OSError(f"Failed to verify proposal marker write to {target_path}.")
        target_updated = True

    target_rel = rel_posix(target_path, config.vault_root)
    updated_proposals_text = _update_single_proposal_line(
        proposals_text,
        line_no=proposal.line_no,
        new_prefix="- [x]",
        suffix_tag=f"_[approved: {ts} -> {target_rel}]_",
    )
    atomic_write_text(proposals_path, updated_proposals_text)

    updated_list = _parse_proposals_text(updated_proposals_text)
    updated_proposal = next(
        (item for item in updated_list if item.id == proposal.id),
        proposal,
    )
    return ProposalActionResult(
        proposal=updated_proposal,
        action="approve",
        target_file=str(target_path),
        proposals_file=str(proposals_path),
        already_processed=False,
        target_updated=target_updated,
        proposals_updated=True,
    )


def reject_proposal(
    config: VaultConfig,
    identifier: str,
    *,
    reason: str = "",
    now: datetime | None = None,
) -> ProposalActionResult:
    """Reject a pending proposal in `proposals.md` (`- [-]`) without touching targets."""
    guard = PrivacyGuard(config)
    proposals_path = _assert_proposals_file_public(config, guard)
    if not proposals_path.exists():
        raise ValueError(f"Proposal not found: {identifier!r}")

    proposals_text = proposals_path.read_text(encoding="utf-8")
    all_proposals = _parse_proposals_text(proposals_text)
    proposal = _find_proposal(all_proposals, identifier)

    if proposal.status == "approved":
        raise ValueError(f"Cannot reject already-approved proposal {proposal.id}.")

    clean_reason = " ".join(reason.strip().split())
    if proposal.status == "rejected":
        return ProposalActionResult(
            proposal=proposal,
            action="reject",
            target_file=None,
            proposals_file=str(proposals_path),
            already_processed=True,
            target_updated=False,
            proposals_updated=False,
            reason=proposal.rejected_reason or clean_reason,
            rejected_at=proposal.rejected_at,
        )

    ts = (now if now is not None else datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    tag = (
        f"_[rejected: {ts}; reason: {clean_reason}]_"
        if clean_reason
        else f"_[rejected: {ts}]_"
    )
    updated_proposals_text = _move_pending_line_to_rejected_section(
        proposals_text,
        line_no=proposal.line_no,
        suffix_tag=tag,
    )
    atomic_write_text(proposals_path, updated_proposals_text)

    updated_list = _parse_proposals_text(updated_proposals_text)
    updated_proposal = next(
        (item for item in updated_list if item.id == proposal.id),
        proposal,
    )
    return ProposalActionResult(
        proposal=updated_proposal,
        action="reject",
        target_file=None,
        proposals_file=str(proposals_path),
        already_processed=False,
        target_updated=False,
        proposals_updated=True,
        reason=clean_reason,
        rejected_at=ts,
    )


def format_proposals_list(proposals: list[Proposal], *, status: str = "pending") -> str:
    """Render a human-readable summary of proposals."""
    if not proposals:
        return f"No {status} proposals found."

    lines = [f"Proposals ({status}): {len(proposals)}"]
    for item in proposals:
        idx_prefix = f"#{item.pending_index} " if item.pending_index is not None else ""
        target_label = item.target or "untargeted"
        lines.append(
            f"- {idx_prefix}[{item.id}] ({item.status}) [{target_label}] {item.summary}"
        )
        details: list[str] = []
        if item.created_date:
            details.append(f"date={item.created_date}")
        if item.rationale:
            details.append(f"rationale={item.rationale}")
        if item.source:
            details.append(f"source={item.source}")
        if item.quote:
            details.append(f"quote={json.dumps(item.quote, ensure_ascii=False)}")
        if item.rejected_at:
            details.append(f"rejected_at={item.rejected_at}")
        if item.rejected_reason:
            details.append(f"rejected_reason={item.rejected_reason}")
        if details:
            lines.append(f"    {' | '.join(details)}")
    return "\n".join(lines)


def format_proposal_action(result: ProposalActionResult) -> str:
    """Render a concise summary of an approve/reject action."""
    if result.action == "approve":
        if result.already_processed:
            return f"Proposal {result.proposal.id} was already approved (no changes)."
        return (
            f"Approved {result.proposal.id} -> {result.target_file} "
            f"(updated {result.proposals_file})"
        )
    if result.already_processed:
        return f"Proposal {result.proposal.id} was already rejected (no changes)."
    reason_note = f" (reason: {result.reason})" if result.reason else ""
    return f"Rejected {result.proposal.id}{reason_note} in {result.proposals_file}"
