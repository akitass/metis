"""Markdown-backed Task Engine (`tasks/<id>.md`) with revision optimistic locking and strict evidence validation.

Design invariants:
- Pure Python 3.11+ standard library only.
- Lazy `tasks/` directory: created on-demand on first `create_task` (or via `metis init --scaffold`).
- Single-file Markdown persistence (`<tasks>/<id>.md`) with validated YAML frontmatter + body.
- Revision optimistic locking: `update_task` requires `expected_revision`, rejects mismatches
  with `TaskConflictError` (CLI exit code 2), increments `revision` atomically to `N + 1`,
  writes safely through `metis.writer` / SHA-256 atomic locking, and verifies readback.
- Optional `completion_contract: "strict"` requires vault-relative, existing, non-private,
  non-self `evidence_refs` containing the task `id` as an exact whole word, and forbids
  modifying `completion_criterion` in the same update as transitioning to `done`.
- Fail-closed privacy boundary: `visibility: private` tasks stay hidden from default listings,
  FTS5 search, `brief` titles, and `doctor` public reports.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

from metis._io import _is_link_or_junction, atomic_create_bytes, atomic_write_bytes, rel_posix
from metis.config import VaultConfig
from metis.frontmatter import parse_frontmatter
from metis.privacy import PrivacyGuard, _is_same_or_child
from metis.writer import (
    ConflictError,
    ProtectedNoteError,
    _is_protected_note,
    create_note,
    edit_note,
)

TASK_KIND = "task"
VALID_TASK_STATUSES: tuple[str, ...] = (
    "inbox",
    "active",
    "waiting",
    "blocked",
    "done",
    "cancelled",
)
OPEN_TASK_STATUSES: tuple[str, ...] = ("active", "blocked", "waiting")
VALID_TASK_VISIBILITIES: tuple[str, ...] = ("internal", "private")
VALID_COMPLETION_CONTRACTS: tuple[str, ...] = ("standard", "strict")

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_UNSET: Any = object()


class TaskValidationError(ValueError):
    """Raised when a task payload, ID, schema, or strict completion contract is invalid."""


class TaskConflictError(ValueError):
    """Raised when a task update fails optimistic revision/SHA-256 concurrency checking."""

    def __init__(
        self,
        task_id: str,
        expected_revision: int,
        current_revision: int,
        message: str | None = None,
    ) -> None:
        self.task_id = task_id
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        detail = message or (
            f"Revision conflict updating task '{task_id}': "
            f"expected revision {expected_revision}, but current revision is {current_revision}. "
            "Re-read the task and retry with the latest --expected-revision."
        )
        super().__init__(detail)


@dataclass(frozen=True)
class Task:
    """Validated task stored at `<tasks_dir>/<id>.md`."""

    id: str
    title: str
    kind: str
    revision: int
    status: str
    visibility: str
    created_at: str
    updated_at: str
    owner: str = ""
    project: str = ""
    due: str = ""
    tags: tuple[str, ...] = ()
    completion_contract: str = "standard"
    completion_criterion: str = ""
    evidence_refs: tuple[str, ...] = ()
    body: str = ""
    path: str = ""
    sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "kind": self.kind,
            "revision": self.revision,
            "status": self.status,
            "visibility": self.visibility,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "owner": self.owner,
            "project": self.project,
            "due": self.due,
            "tags": list(self.tags),
            "completion_contract": self.completion_contract,
            "completion_criterion": self.completion_criterion,
            "evidence_refs": list(self.evidence_refs),
            "body": self.body,
            "path": self.path,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class TaskAuditSummary:
    """Strictly read-only structural health audit for `<tasks_dir>/`."""

    tasks_dir_exists: bool
    total_public_tasks: int = 0
    malformed_files: tuple[str, ...] = ()
    duplicate_ids: tuple[str, ...] = ()
    broken_strict_tasks: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()

    @property
    def has_issues(self) -> bool:
        return bool(self.issues)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tasks_dir_exists": self.tasks_dir_exists,
            "total_public_tasks": self.total_public_tasks,
            "malformed_files": list(self.malformed_files),
            "duplicate_ids": list(self.duplicate_ids),
            "broken_strict_tasks": list(self.broken_strict_tasks),
            "issues": list(self.issues),
        }


def validate_task_id(raw_id: str) -> str:
    """Validate task ID fail-closed against traversal, hidden paths, NTFS ADS, and invalid chars."""
    if not isinstance(raw_id, str):
        raise TaskValidationError("Task id must be a non-empty string.")
    if any(ord(ch) < 0x20 or ch in ("\x00", "\r", "\n", "\t") for ch in raw_id):
        raise TaskValidationError(f"Task id contains control characters: {raw_id!r}")
    cleaned = raw_id.strip()
    if not cleaned or cleaned != raw_id:
        raise TaskValidationError(f"Task id must not be empty or have leading/trailing whitespace: {raw_id!r}")
    if any(sep in cleaned for sep in ("/", "\\", ":")):
        raise TaskValidationError(f"Task id must not contain path separators or ':': {raw_id!r}")
    if ".." in cleaned or cleaned.startswith(".") or cleaned.endswith((".", " ")):
        raise TaskValidationError(f"Task id must not contain '..', leading '.', or trailing '.': {raw_id!r}")
    if not _TASK_ID_RE.match(cleaned):
        raise TaskValidationError(
            f"Task id {raw_id!r} is invalid; expected 1-64 characters matching [A-Za-z0-9][A-Za-z0-9._-]*."
        )
    base_name = cleaned.split(".", 1)[0].lower()
    if base_name in _WINDOWS_RESERVED_NAMES:
        raise TaskValidationError(f"Task id uses a reserved OS device name: {raw_id!r}")
    return cleaned


def _validate_single_line_str(value: Any, *, field_name: str, required: bool = False) -> str:
    if value is None:
        if required:
            raise TaskValidationError(f"Task field '{field_name}' is required.")
        return ""
    if not isinstance(value, str):
        raise TaskValidationError(f"Task field '{field_name}' must be a string.")
    if "\x00" in value or "\r" in value or "\n" in value:
        raise TaskValidationError(f"Task field '{field_name}' must be a single line without control characters.")
    cleaned = value.strip()
    if required and not cleaned:
        raise TaskValidationError(f"Task field '{field_name}' must be a non-empty string.")
    return cleaned


def _validate_enum(value: Any, *, field_name: str, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TaskValidationError(f"Task field '{field_name}' must be one of {allowed}.")
    lowered = value.strip().lower()
    if lowered not in allowed:
        raise TaskValidationError(
            f"Invalid task {field_name} {value!r}; expected one of {allowed}."
        )
    return lowered


def _validate_str_tuple(value: Any, *, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise TaskValidationError(f"Task field '{field_name}' must be a list of strings.")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise TaskValidationError(f"All entries in task field '{field_name}' must be strings.")
        if "\x00" in item or "\r" in item or "\n" in item:
            raise TaskValidationError(f"Task field '{field_name}' entry contains invalid control characters.")
        cleaned = item.strip()
        if not cleaned:
            raise TaskValidationError(f"Task field '{field_name}' cannot contain empty entries.")
        if cleaned not in out:
            out.append(cleaned)
    return tuple(out)


def _validate_iso_timestamp(value: Any, *, field_name: str) -> str:
    raw = _validate_single_line_str(value, field_name=field_name, required=True)
    probe = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        datetime.fromisoformat(probe)
    except ValueError as exc:
        raise TaskValidationError(f"Task field '{field_name}' is not a valid ISO-8601 timestamp: {raw!r}") from exc
    return raw


def _parse_positive_revision(value: Any, *, field_name: str = "revision") -> int:
    if isinstance(value, bool):
        raise TaskValidationError(f"Task field '{field_name}' must be a positive integer.")
    if isinstance(value, int):
        rev = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        rev = int(value.strip())
    else:
        raise TaskValidationError(f"Task field '{field_name}' must be a positive integer, got: {value!r}")
    if rev < 1:
        raise TaskValidationError(f"Task field '{field_name}' must be >= 1, got: {rev}")
    return rev


def _build_task_id_word_pattern(task_id: str) -> re.Pattern[str]:
    """Build Unicode-aware word-boundary regex for `task_id` (blocks `T-10`/`T-1ş`/`ğT-1`/`T-1.2`)."""
    return re.compile(
        rf"(?<!\w)(?<!-)(?<!\w\.){re.escape(task_id)}(?!\w)(?!-)(?!\.\w)"
    )


def _check_lexical_tasks_dir(config: VaultConfig) -> tuple[Path, Path]:
    """Return `(lexical_tasks_dir, resolved_tasks_dir)` after checking segments and symlinks/junctions."""
    raw_tasks = config.paths.tasks.strip().replace("\\", "/")
    if any(ord(ch) < 0x20 or ch in ("\x00", "\r", "\n", ":") for ch in raw_tasks):
        raise TaskValidationError(f"Configured tasks path contains invalid characters: {config.paths.tasks!r}")
    parts = [part for part in raw_tasks.split("/") if part and part != "."]
    if not parts:
        raise TaskValidationError(f"Configured tasks path is invalid: {config.paths.tasks!r}")
    for part in parts:
        if part.startswith(".") or part.endswith((".", " ")):
            raise TaskValidationError(f"Configured tasks path contains invalid segment: {config.paths.tasks!r}")

    root = config.vault_root.resolve()
    lexical_dir = root.joinpath(*parts)
    for ancestor in (lexical_dir, *lexical_dir.parents):
        if ancestor == root:
            break
        if _is_link_or_junction(ancestor):
            raise TaskValidationError("Configured tasks directory cannot traverse a symlink or junction.")

    tasks_dir = config.tasks_dir
    return lexical_dir, tasks_dir


def _validate_tasks_dir_safe(config: VaultConfig) -> Path:
    lexical_dir, tasks_dir = _check_lexical_tasks_dir(config)
    guard = PrivacyGuard(config)
    if (
        guard.is_private_path(lexical_dir)
        or guard.is_hidden_path(lexical_dir)
        or guard.is_private_path(tasks_dir)
        or guard.is_hidden_path(tasks_dir)
    ):
        raise TaskValidationError("Configured tasks directory resolves inside a private or hidden path.")
    if lexical_dir.exists() and not lexical_dir.is_dir():
        raise TaskValidationError(f"Configured tasks path exists and is not a directory: {lexical_dir}")
    return tasks_dir


def _resolve_task_file_path(config: VaultConfig, task_id: str) -> Path:
    clean_id = validate_task_id(task_id)
    tasks_dir = _validate_tasks_dir_safe(config)
    root = config.vault_root.resolve()
    target = tasks_dir / f"{clean_id}.md"
    if _is_link_or_junction(target):
        raise TaskValidationError(f"Task file cannot be a symlink or junction: {clean_id}")
    resolved = target.resolve()
    if not _is_same_or_child(resolved, tasks_dir.resolve()) or not _is_same_or_child(resolved, root):
        raise TaskValidationError(f"Task path escapes tasks directory: {clean_id!r}")
    return target


def _normalize_evidence_ref_path(config: VaultConfig, raw_ref: str) -> tuple[str, Path]:
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        raise TaskValidationError("Evidence reference must be a non-empty vault-relative file path.")
    if any(ord(ch) < 0x20 or ch in ("\x00", "\r", "\n") for ch in raw_ref):
        raise TaskValidationError(f"Evidence reference contains control characters: {raw_ref!r}")

    cleaned = raw_ref.strip().replace("\\", "/")
    if ":" in cleaned or PureWindowsPath(cleaned).drive:
        raise TaskValidationError(f"Evidence reference must be a clean vault-relative path without ':': {raw_ref!r}")
    cand = Path(cleaned)
    if cand.is_absolute() or cleaned.startswith("/") or bool(cand.anchor):
        raise TaskValidationError(f"Evidence reference must be vault-relative, got: {raw_ref!r}")
    if ".." in cand.parts:
        raise TaskValidationError(f"Evidence reference must not contain '..': {raw_ref!r}")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    parts = [part for part in cleaned.split("/") if part]
    if not parts:
        raise TaskValidationError(f"Evidence reference must name a file: {raw_ref!r}")
    for part in parts:
        if part.startswith("."):
            raise TaskValidationError(f"Evidence reference cannot point inside hidden paths: {raw_ref!r}")
        if part.endswith((".", " ")):
            raise TaskValidationError(f"Evidence reference has invalid trailing dot/space: {raw_ref!r}")

    root = config.vault_root.resolve()
    target = root.joinpath(*parts)
    for ancestor in (target, *target.parents):
        if ancestor == root:
            break
        if _is_link_or_junction(ancestor):
            raise TaskValidationError(f"Evidence reference cannot traverse symlinks or junctions: {raw_ref!r}")

    resolved = target.resolve()
    if not _is_same_or_child(resolved, root) or resolved == root:
        raise TaskValidationError(f"Evidence reference escapes vault root: {raw_ref!r}")
    return rel_posix(resolved, root), target


def validate_strict_evidence(
    config: VaultConfig,
    *,
    task_id: str,
    task_path: Path,
    evidence_refs: tuple[str, ...] | list[str],
) -> tuple[str, ...]:
    """Validate all `evidence_refs` for a `completion_contract: strict` task moving to `done`.

    Checks every ref exists inside the vault, obeys `PrivacyGuard`, is not the task's
    own file, and contains `task_id` as an exact whole word.
    """
    clean_id = validate_task_id(task_id)
    refs = _validate_str_tuple(evidence_refs, field_name="evidence_refs")
    if not refs:
        raise TaskValidationError(
            f"Strict task '{clean_id}' requires at least one valid vault-relative file in "
            "'evidence_refs' before transitioning to 'done'."
        )

    guard = PrivacyGuard(config)
    root = config.vault_root.resolve()
    task_resolved = task_path.resolve()
    task_rel_lower = rel_posix(task_resolved, root).lower()
    word_re = _build_task_id_word_pattern(clean_id)

    normalized_refs: list[str] = []
    for raw_ref in refs:
        rel_ref, target = _normalize_evidence_ref_path(config, raw_ref)
        if guard.is_private_path(target) or guard.is_hidden_path(target):
            raise TaskValidationError(
                f"Evidence reference '{raw_ref}' violates the privacy/hidden boundary."
            )
        if not target.exists():
            raise TaskValidationError(f"Evidence file does not exist: '{rel_ref}'.")
        if not target.is_file():
            raise TaskValidationError(f"Evidence reference is not a regular file: '{rel_ref}'.")
        if target.resolve() == task_resolved or rel_ref.lower() == task_rel_lower:
            raise TaskValidationError(
                f"Evidence reference '{rel_ref}' cannot be the task's own file."
            )
        if guard.is_private_file(target):
            raise TaskValidationError(
                f"Evidence file '{rel_ref}' is private or unreadable (fail-closed)."
            )
        content = guard.read_public_text(target)
        if content is None:
            raise TaskValidationError(
                f"Evidence file '{rel_ref}' could not be read as public UTF-8 text."
            )
        if not word_re.search(content):
            raise TaskValidationError(
                f"Evidence file '{rel_ref}' does not reference task id '{clean_id}' as a whole word."
            )
        if rel_ref not in normalized_refs:
            normalized_refs.append(rel_ref)

    return tuple(normalized_refs)


def render_task_markdown(task: Task) -> str:
    """Serialize a `Task` into deterministic YAML frontmatter + Markdown body."""

    def _q(val: str) -> str:
        return json.dumps(val, ensure_ascii=False)

    def _q_list(items: tuple[str, ...]) -> str:
        return "[" + ", ".join(_q(x) for x in items) + "]"

    lines = [
        "---",
        f"id: {_q(task.id)}",
        f"title: {_q(task.title)}",
        f"kind: {_q(TASK_KIND)}",
        f"revision: {task.revision}",
        f"status: {_q(task.status)}",
        f"visibility: {_q(task.visibility)}",
        f"created_at: {_q(task.created_at)}",
        f"updated_at: {_q(task.updated_at)}",
    ]
    if task.owner:
        lines.append(f"owner: {_q(task.owner)}")
    if task.project:
        lines.append(f"project: {_q(task.project)}")
    if task.due:
        lines.append(f"due: {_q(task.due)}")
    if task.tags:
        lines.append(f"tags: {_q_list(task.tags)}")
    if task.completion_contract != "standard":
        lines.append(f"completion_contract: {_q(task.completion_contract)}")
    if task.completion_criterion:
        lines.append(f"completion_criterion: {_q(task.completion_criterion)}")
    if task.evidence_refs:
        lines.append(f"evidence_refs: {_q_list(task.evidence_refs)}")
    lines.append("---")

    clean_body = (task.body or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if clean_body:
        return "\n".join(lines) + "\n\n" + clean_body + "\n"
    return "\n".join(lines) + "\n"


def parse_task_markdown(
    text: str,
    *,
    path: str = "",
    sha256: str = "",
) -> Task:
    """Parse and strictly validate a task Markdown document."""
    fm = parse_frontmatter(text)
    if not fm.has_frontmatter or not fm.closed:
        raise TaskValidationError(
            f"Task file {path or '<memory>'} must have closed YAML frontmatter."
        )
    data = fm.data

    task_id = validate_task_id(data.get("id"))  # type: ignore[arg-type]
    title = _validate_single_line_str(data.get("title"), field_name="title", required=True)
    kind = _validate_single_line_str(data.get("kind"), field_name="kind", required=True).lower()
    if kind != TASK_KIND:
        raise TaskValidationError(f"Task field 'kind' must be {TASK_KIND!r}, got: {kind!r}")
    revision = _parse_positive_revision(data.get("revision"), field_name="revision")
    status = _validate_enum(data.get("status"), field_name="status", allowed=VALID_TASK_STATUSES)
    visibility = _validate_enum(
        data.get("visibility"), field_name="visibility", allowed=VALID_TASK_VISIBILITIES
    )
    created_at = _validate_iso_timestamp(data.get("created_at"), field_name="created_at")
    updated_at = _validate_iso_timestamp(data.get("updated_at"), field_name="updated_at")

    def _opt_str(key: str) -> str:
        raw_val = data.get(key)
        # Bare YAML key (`owner:`) parses as empty list in frontmatter.py; treat as empty string.
        if isinstance(raw_val, list) and not raw_val:
            return ""
        return _validate_single_line_str(raw_val, field_name=key)

    owner = _opt_str("owner")
    project = _opt_str("project")
    due = _opt_str("due")
    tags = _validate_str_tuple(data.get("tags"), field_name="tags")
    raw_contract = data.get("completion_contract")
    completion_contract = (
        "standard"
        if raw_contract is None
        or (isinstance(raw_contract, list) and not raw_contract)
        or (isinstance(raw_contract, str) and not raw_contract.strip())
        else _validate_enum(
            raw_contract,
            field_name="completion_contract",
            allowed=VALID_COMPLETION_CONTRACTS,
        )
    )
    completion_criterion = _opt_str("completion_criterion")
    evidence_refs = _validate_str_tuple(data.get("evidence_refs"), field_name="evidence_refs")
    body = fm.body.strip("\n")

    return Task(
        id=task_id,
        title=title,
        kind=TASK_KIND,
        revision=revision,
        status=status,
        visibility=visibility,
        created_at=created_at,
        updated_at=updated_at,
        owner=owner,
        project=project,
        due=due,
        tags=tags,
        completion_contract=completion_contract,
        completion_criterion=completion_criterion,
        evidence_refs=evidence_refs,
        body=body,
        path=path,
        sha256=sha256,
    )


def _verify_task_readback(target: Path, rel_path: str, expected: Task) -> Task:
    raw_bytes = target.read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    parsed = parse_task_markdown(
        raw_bytes.decode("utf-8"),
        path=rel_path,
        sha256=actual_sha,
    )
    mismatches: list[str] = []
    for attr in (
        "id",
        "title",
        "kind",
        "revision",
        "status",
        "visibility",
        "created_at",
        "updated_at",
        "owner",
        "project",
        "due",
        "tags",
        "completion_contract",
        "completion_criterion",
        "evidence_refs",
        "body",
    ):
        if getattr(parsed, attr) != getattr(expected, attr):
            mismatches.append(attr)
    if mismatches:
        raise OSError(
            f"Post-write task verification failed for '{rel_path}' on field(s): {', '.join(mismatches)}"
        )
    return parsed


def _check_existing_id_collision(tasks_dir: Path, clean_id: str) -> None:
    if not tasks_dir.is_dir():
        return
    lower_target = clean_id.lower()
    for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith(".") or _is_link_or_junction(entry):
            continue
        if entry.suffix.lower() != ".md" or not entry.is_file():
            continue
        if entry.stem.lower() == lower_target:
            raise FileExistsError(f"Task '{clean_id}' already exists.")
        try:
            fm = parse_frontmatter(entry.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError):
            continue
        existing_id = fm.data.get("id")
        if isinstance(existing_id, str) and existing_id.strip().lower() == lower_target:
            raise FileExistsError(f"Task id '{clean_id}' already exists.")


def create_task(
    config: VaultConfig,
    *,
    task_id: str,
    title: str,
    status: str = "inbox",
    visibility: str = "internal",
    owner: str = "",
    project: str = "",
    due: str = "",
    tags: tuple[str, ...] | list[str] = (),
    completion_contract: str = "standard",
    completion_criterion: str = "",
    evidence_refs: tuple[str, ...] | list[str] = (),
    body: str = "",
    now: datetime | None = None,
) -> Task:
    """Create a brand-new task at `<tasks_dir>/<id>.md` atomically and verify readback."""
    clean_id = validate_task_id(task_id)
    clean_title = _validate_single_line_str(title, field_name="title", required=True)
    clean_status = _validate_enum(status, field_name="status", allowed=VALID_TASK_STATUSES)
    clean_visibility = _validate_enum(
        visibility, field_name="visibility", allowed=VALID_TASK_VISIBILITIES
    )
    clean_owner = _validate_single_line_str(owner, field_name="owner")
    clean_project = _validate_single_line_str(project, field_name="project")
    clean_due = _validate_single_line_str(due, field_name="due")
    clean_tags = _validate_str_tuple(tags, field_name="tags")
    clean_contract = _validate_enum(
        completion_contract,
        field_name="completion_contract",
        allowed=VALID_COMPLETION_CONTRACTS,
    )
    clean_criterion = _validate_single_line_str(
        completion_criterion, field_name="completion_criterion"
    )
    clean_evidence = _validate_str_tuple(evidence_refs, field_name="evidence_refs")
    if body is None:
        clean_body = ""
    elif not isinstance(body, str):
        raise TaskValidationError("Task body must be a string.")
    else:
        clean_body = body.replace("\r\n", "\n").replace("\r", "\n").strip("\n")

    tasks_dir = _validate_tasks_dir_safe(config)
    target = _resolve_task_file_path(config, clean_id)
    root = config.vault_root.resolve()
    rel_path = rel_posix(target, root)

    guard = PrivacyGuard(config)
    if guard.is_private_path(target) or guard.is_hidden_path(target):
        raise TaskValidationError(f"Task path '{rel_path}' resolves inside a private or hidden path.")
    if _is_protected_note(config, target):
        raise ProtectedNoteError(rel_path)

    if target.exists() or _is_link_or_junction(target):
        raise FileExistsError(f"Task already exists: {rel_path}")
    _check_existing_id_collision(tasks_dir, clean_id)

    if clean_contract == "strict" and clean_status == "done":
        clean_evidence = validate_strict_evidence(
            config,
            task_id=clean_id,
            task_path=target,
            evidence_refs=clean_evidence,
        )

    iso_now = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    task = Task(
        id=clean_id,
        title=clean_title,
        kind=TASK_KIND,
        revision=1,
        status=clean_status,
        visibility=clean_visibility,
        created_at=iso_now,
        updated_at=iso_now,
        owner=clean_owner,
        project=clean_project,
        due=clean_due,
        tags=clean_tags,
        completion_contract=clean_contract,
        completion_criterion=clean_criterion,
        evidence_refs=clean_evidence,
        body=clean_body,
        path=rel_path,
    )
    rendered = render_task_markdown(task)

    if clean_visibility == "internal":
        create_note(config, rel_path, rendered)
    else:
        atomic_create_bytes(target, rendered.encode("utf-8"))

    return _verify_task_readback(target, rel_path, task)


def _has_exact_case_filename(target: Path) -> bool:
    """Verify `target.name` exists with exact on-disk casing in its parent directory.

    On macOS case-insensitive APFS, `Path.resolve()` (`realpath()`) keeps the
    caller's requested casing rather than normalizing to the directory entry, so
    checking `os.listdir(target.parent)` enforces exact-case matching across
    Linux, Windows NTFS, and macOS APFS before reading any file content.
    """
    try:
        return target.name in os.listdir(target.parent)
    except OSError:
        return False


def _read_existing_task_file(config: VaultConfig, task_id: str) -> tuple[Task, Path, str]:
    clean_id = validate_task_id(task_id)
    target = _resolve_task_file_path(config, clean_id)
    root = config.vault_root.resolve()
    rel_path = rel_posix(target, root)

    guard = PrivacyGuard(config)
    if guard.is_private_path(target) or guard.is_hidden_path(target):
        raise ValueError(f"Task '{clean_id}' resolves inside a private or hidden path.")

    if not target.exists():
        raise FileNotFoundError(f"Task not found: {clean_id}")
    if not target.is_file():
        raise TaskValidationError(f"Task path is not a regular file: {rel_path}")
    # Enforce exact ID case matching across case-insensitive filesystems (Windows/macOS)
    # before inspecting content so wrong-case probes never leak private task existence.
    if not _has_exact_case_filename(target) or target.resolve().stem != clean_id:
        raise FileNotFoundError(f"Task not found: {clean_id}")

    raw_bytes = target.read_bytes()
    current_sha = hashlib.sha256(raw_bytes).hexdigest()
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TaskValidationError(f"Task file '{rel_path}' is not valid UTF-8: {exc}") from exc

    task = parse_task_markdown(raw_text, path=rel_path, sha256=current_sha)
    if task.id != clean_id:
        if task.visibility == "private":
            raise FileNotFoundError(f"Task not found: {clean_id}")
        raise TaskValidationError(
            f"Task file '{rel_path}' declares id '{task.id}', expected '{clean_id}'."
        )
    return task, target, current_sha


def update_task(
    config: VaultConfig,
    *,
    task_id: str,
    expected_revision: int,
    title: Any = _UNSET,
    status: Any = _UNSET,
    visibility: Any = _UNSET,
    owner: Any = _UNSET,
    project: Any = _UNSET,
    due: Any = _UNSET,
    tags: Any = _UNSET,
    completion_contract: Any = _UNSET,
    completion_criterion: Any = _UNSET,
    evidence_refs: Any = _UNSET,
    body: Any = _UNSET,
    include_private: bool = False,
    now: datetime | None = None,
) -> Task:
    """Atomically update an existing task with strict revision optimistic locking and readback verification."""
    clean_id = validate_task_id(task_id)
    expected_rev = _parse_positive_revision(expected_revision, field_name="expected_revision")
    existing, target, current_sha = _read_existing_task_file(config, clean_id)

    if existing.visibility == "private" and not include_private:
        raise ValueError(
            f"Task '{clean_id}' has visibility 'private'. Pass --include-private to update it."
        )
    if _is_protected_note(config, target):
        raise ProtectedNoteError(existing.path)

    if existing.revision != expected_rev:
        raise TaskConflictError(
            task_id=clean_id,
            expected_revision=expected_rev,
            current_revision=existing.revision,
        )

    new_title = (
        existing.title
        if title is _UNSET
        else _validate_single_line_str(title, field_name="title", required=True)
    )
    new_status = (
        existing.status
        if status is _UNSET
        else _validate_enum(status, field_name="status", allowed=VALID_TASK_STATUSES)
    )
    new_visibility = (
        existing.visibility
        if visibility is _UNSET
        else _validate_enum(visibility, field_name="visibility", allowed=VALID_TASK_VISIBILITIES)
    )
    new_owner = (
        existing.owner
        if owner is _UNSET
        else _validate_single_line_str(owner, field_name="owner")
    )
    new_project = (
        existing.project
        if project is _UNSET
        else _validate_single_line_str(project, field_name="project")
    )
    new_due = (
        existing.due
        if due is _UNSET
        else _validate_single_line_str(due, field_name="due")
    )
    new_tags = (
        existing.tags
        if tags is _UNSET
        else _validate_str_tuple(tags, field_name="tags")
    )
    new_contract = (
        existing.completion_contract
        if completion_contract is _UNSET
        else _validate_enum(
            completion_contract,
            field_name="completion_contract",
            allowed=VALID_COMPLETION_CONTRACTS,
        )
    )
    new_criterion = (
        existing.completion_criterion
        if completion_criterion is _UNSET
        else _validate_single_line_str(completion_criterion, field_name="completion_criterion")
    )
    new_evidence = (
        existing.evidence_refs
        if evidence_refs is _UNSET
        else _validate_str_tuple(evidence_refs, field_name="evidence_refs")
    )
    if body is _UNSET:
        new_body = existing.body
    elif body is None:
        new_body = ""
    else:
        if not isinstance(body, str):
            raise TaskValidationError("Task body must be a string.")
        new_body = body.replace("\r\n", "\n").replace("\r", "\n").strip("\n")

    # Strict completion contract rules on `done` (never required for `cancelled` or `standard`).
    if existing.completion_contract == "strict" and new_contract != "strict" and new_status == "done":
        raise TaskValidationError(
            f"Cannot downgrade 'completion_contract' from 'strict' in the same update that transitions "
            f"task '{clean_id}' to 'done'. Update 'completion_contract' in a separate revision first."
        )
    if new_contract == "strict" and new_status == "done":
        if new_criterion != existing.completion_criterion:
            raise TaskValidationError(
                f"Cannot modify 'completion_criterion' in the same update that transitions strict "
                f"task '{clean_id}' to 'done'. Update 'completion_criterion' in a separate revision first."
            )
        new_evidence = validate_strict_evidence(
            config,
            task_id=clean_id,
            task_path=target,
            evidence_refs=new_evidence,
        )

    iso_now = (now if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    updated = Task(
        id=existing.id,
        title=new_title,
        kind=TASK_KIND,
        revision=existing.revision + 1,
        status=new_status,
        visibility=new_visibility,
        created_at=existing.created_at,
        updated_at=iso_now,
        owner=new_owner,
        project=new_project,
        due=new_due,
        tags=new_tags,
        completion_contract=new_contract,
        completion_criterion=new_criterion,
        evidence_refs=new_evidence,
        body=new_body,
        path=existing.path,
    )
    rendered = render_task_markdown(updated)

    if existing.visibility == "internal" and new_visibility == "internal":
        try:
            edit_note(
                config,
                existing.path,
                expected_sha256=current_sha,
                content=rendered,
            )
        except ConflictError as exc:
            latest_rev = existing.revision
            try:
                latest_task, _, _ = _read_existing_task_file(config, clean_id)
                latest_rev = latest_task.revision
            except Exception:
                pass
            raise TaskConflictError(
                task_id=clean_id,
                expected_revision=expected_rev,
                current_revision=latest_rev,
                message=f"Concurrent modification detected while updating task '{clean_id}': {exc}",
            ) from exc
    else:
        # Private tasks (or visibility transitions) enforce the same raw-byte SHA-256 lock + atomic write.
        if _is_link_or_junction(target):
            raise TaskValidationError(f"Task file cannot be a symlink or junction: {clean_id}")
        latest_bytes = target.read_bytes()
        latest_sha = hashlib.sha256(latest_bytes).hexdigest()
        if latest_sha != current_sha:
            latest_rev = existing.revision
            try:
                latest_rev = parse_task_markdown(latest_bytes.decode("utf-8"), path=existing.path).revision
            except Exception:
                pass
            raise TaskConflictError(
                task_id=clean_id,
                expected_revision=expected_rev,
                current_revision=latest_rev,
            )
        atomic_write_bytes(target, rendered.encode("utf-8"))

    return _verify_task_readback(target, existing.path, updated)


def get_task(
    config: VaultConfig,
    task_id: str,
    *,
    include_private: bool = False,
) -> Task:
    """Read and return a single validated task, hiding `visibility: private` unless opted in."""
    task, _, _ = _read_existing_task_file(config, task_id)
    if task.visibility == "private" and not include_private:
        raise ValueError(
            f"Task '{task.id}' has visibility 'private'. Pass --include-private to inspect it."
        )
    return task


def list_tasks(
    config: VaultConfig,
    *,
    status: str | None = None,
    project: str | None = None,
    owner: str | None = None,
    include_private: bool = False,
) -> list[Task]:
    """List tasks from `<tasks_dir>/` with optional filtering (hides private tasks by default)."""
    if status is None or (isinstance(status, str) and not status.strip()):
        status_filter = None
    else:
        status_filter = _validate_enum(status, field_name="status", allowed=VALID_TASK_STATUSES)
    project_filter = project.strip().lower() if isinstance(project, str) and project.strip() else None
    owner_filter = owner.strip().lower() if isinstance(owner, str) and owner.strip() else None

    try:
        lexical_dir, tasks_dir = _check_lexical_tasks_dir(config)
    except TaskValidationError:
        return []
    if not lexical_dir.is_dir():
        return []

    guard = PrivacyGuard(config)
    if (
        guard.is_private_path(lexical_dir)
        or guard.is_hidden_path(lexical_dir)
        or guard.is_private_path(tasks_dir)
        or guard.is_hidden_path(tasks_dir)
    ):
        return []

    root = config.vault_root.resolve()
    results: list[Task] = []
    for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith(".") or entry.suffix.lower() != ".md":
            continue
        if _is_link_or_junction(entry) or not entry.is_file():
            continue
        if guard.is_private_path(entry) or guard.is_hidden_path(entry):
            continue
        try:
            raw_bytes = entry.read_bytes()
            raw_text = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not include_private and guard.is_private_text(raw_text):
            continue
        rel_path = rel_posix(entry, root)
        sha = hashlib.sha256(raw_bytes).hexdigest()
        try:
            task = parse_task_markdown(raw_text, path=rel_path, sha256=sha)
        except TaskValidationError:
            continue
        if task.id.lower() != entry.stem.lower():
            continue
        if task.visibility == "private" and not include_private:
            continue
        if status_filter and task.status != status_filter:
            continue
        if project_filter and task.project.lower() != project_filter:
            continue
        if owner_filter and task.owner.lower() != owner_filter:
            continue
        results.append(task)

    return results


def summarize_open_tasks(config: VaultConfig) -> dict[str, int]:
    """Return read-only counts of public open tasks (`active`, `blocked`, `waiting`) for `metis brief`."""
    counts = {name: 0 for name in OPEN_TASK_STATUSES}
    for task in list_tasks(config, include_private=False):
        if task.status in counts:
            counts[task.status] += 1
    return counts


def audit_tasks_readonly(config: VaultConfig) -> TaskAuditSummary:
    """Strictly read-only health audit of `<tasks_dir>/` for `metis doctor`.

    Tolerates missing `tasks/` silently. Flags malformed task frontmatter, duplicate task
    IDs across files, and `strict` tasks in `done` status with missing or broken evidence.
    Skips `visibility: private` tasks completely to uphold the privacy hard boundary.
    """
    try:
        lexical_dir, tasks_dir = _check_lexical_tasks_dir(config)
    except TaskValidationError as exc:
        return TaskAuditSummary(tasks_dir_exists=False, issues=(str(exc),))
    if not lexical_dir.exists():
        return TaskAuditSummary(tasks_dir_exists=False)
    if not lexical_dir.is_dir():
        issue = f"Configured tasks path is not a valid directory: {config.paths.tasks}"
        return TaskAuditSummary(tasks_dir_exists=False, issues=(issue,))

    guard = PrivacyGuard(config)
    if (
        guard.is_private_path(lexical_dir)
        or guard.is_hidden_path(lexical_dir)
        or guard.is_private_path(tasks_dir)
        or guard.is_hidden_path(tasks_dir)
    ):
        return TaskAuditSummary(tasks_dir_exists=False)

    root = config.vault_root.resolve()
    malformed: list[str] = []
    duplicate_ids: list[str] = []
    broken_strict: list[str] = []
    issues: list[str] = []
    seen_ids: dict[str, str] = {}
    public_count = 0

    for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith(".") or entry.suffix.lower() != ".md":
            continue
        if _is_link_or_junction(entry) or not entry.is_file():
            continue
        if guard.is_private_path(entry) or guard.is_hidden_path(entry):
            continue

        rel_path = rel_posix(entry, root)
        try:
            raw_bytes = entry.read_bytes()
            raw_text = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            malformed.append(rel_path)
            issues.append(f"Unreadable task file (invalid UTF-8): {rel_path}")
            continue

        # Privacy hard boundary: skip `visibility: private` tasks completely in doctor.
        if guard.is_private_text(raw_text):
            continue

        try:
            task = parse_task_markdown(
                raw_text,
                path=rel_path,
                sha256=hashlib.sha256(raw_bytes).hexdigest(),
            )
        except TaskValidationError as exc:
            malformed.append(rel_path)
            issues.append(f"Malformed task frontmatter in {rel_path}: {exc}")
            continue

        if task.id.lower() != entry.stem.lower():
            malformed.append(rel_path)
            issues.append(
                f"Task file {rel_path} declares id '{task.id}', which does not match filename '{entry.name}'."
            )

        public_count += 1
        id_key = task.id.lower()
        if id_key in seen_ids:
            dup_label = f"{task.id} ({seen_ids[id_key]}, {rel_path})"
            duplicate_ids.append(dup_label)
            issues.append(f"Duplicate task id '{task.id}' found in {seen_ids[id_key]} and {rel_path}.")
        else:
            seen_ids[id_key] = rel_path

        if task.completion_contract == "strict" and task.status == "done":
            try:
                validate_strict_evidence(
                    config,
                    task_id=task.id,
                    task_path=entry,
                    evidence_refs=task.evidence_refs,
                )
            except TaskValidationError as exc:
                broken_strict.append(f"{task.id} ({rel_path})")
                issues.append(f"Strict task '{task.id}' ({rel_path}) has invalid/missing evidence: {exc}")

    return TaskAuditSummary(
        tasks_dir_exists=True,
        total_public_tasks=public_count,
        malformed_files=tuple(malformed),
        duplicate_ids=tuple(duplicate_ids),
        broken_strict_tasks=tuple(broken_strict),
        issues=tuple(issues),
    )


def format_task_human(task: Task) -> str:
    """Render a single task for readable CLI output."""
    lines = [
        f"Task {task.id} (rev {task.revision}) [{task.status}] — {task.title}",
        f"  Path: {task.path} | Visibility: {task.visibility} | Contract: {task.completion_contract}",
        f"  Created: {task.created_at} | Updated: {task.updated_at}",
    ]
    meta_bits: list[str] = []
    if task.owner:
        meta_bits.append(f"Owner: {task.owner}")
    if task.project:
        meta_bits.append(f"Project: {task.project}")
    if task.due:
        meta_bits.append(f"Due: {task.due}")
    if task.tags:
        meta_bits.append(f"Tags: {', '.join(task.tags)}")
    if meta_bits:
        lines.append("  " + " | ".join(meta_bits))
    if task.completion_criterion:
        lines.append(f"  Criterion: {task.completion_criterion}")
    if task.evidence_refs:
        lines.append(f"  Evidence: {', '.join(task.evidence_refs)}")
    if task.body:
        lines.append("---")
        lines.append(task.body)
    return "\n".join(lines)


def format_tasks_list_human(tasks: list[Task]) -> str:
    """Render a task list for readable CLI output."""
    if not tasks:
        return "No matching tasks."
    lines = [f"Tasks ({len(tasks)}):"]
    for task in tasks:
        extras: list[str] = []
        if task.project:
            extras.append(f"project={task.project}")
        if task.owner:
            extras.append(f"owner={task.owner}")
        if task.completion_contract == "strict":
            extras.append("strict")
        if task.visibility == "private":
            extras.append("private")
        meta = f" ({', '.join(extras)})" if extras else ""
        lines.append(f"- {task.id} [rev {task.revision} | {task.status}] {task.title}{meta}")
    return "\n".join(lines)
