"""Deterministic, zero-LLM vault maintenance pipeline (`metis maintain`).

Runs four deterministic steps in order with zero external dependencies and zero
background daemons:
1. Refresh out-of-vault SQLite FTS5 search index (`index`)
2. Losslessly archive overflowing `mind/` entries and old `stream/` logs (`compact`)
   (with an automatic incremental FTS5 refresh if compaction moved/updated files)
3. Strictly read-only health and privacy audit (`doctor`, supporting `--no-python-probe`)
4. Read-only queue and distillation readiness summary (`inbox`, `proposals`, `distill_needed`)

When `dry_run=True`, makes ZERO filesystem or SQLite writes anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from metis.compact import CompactReport, compact_vault
from metis.config import ConfigError, VaultConfig
from metis.distill import _load_distill_state, _scan_public_sources
from metis.doctor import DoctorReport, run_doctor
from metis.privacy import PrivacyGuard
from metis.search import IndexStats, index_vault


@dataclass(frozen=True)
class MaintainDistillSummary:
    """Read-only summary of pending inbox/proposals and whether `distill` has work."""

    inbox_pending: int
    proposals_pending: int
    distill_pending_inbox: int
    distill_pending_stream: int
    distill_needed: bool
    last_distilled_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "inbox_pending": self.inbox_pending,
            "proposals_pending": self.proposals_pending,
            "distill_pending_inbox": self.distill_pending_inbox,
            "distill_pending_stream": self.distill_pending_stream,
            "distill_needed": self.distill_needed,
            "last_distilled_at": self.last_distilled_at,
        }


@dataclass(frozen=True)
class MaintainReport:
    """Structured result of a `metis maintain` run."""

    vault_root: str
    dry_run: bool
    index_stats: IndexStats | None
    compact: CompactReport
    doctor: DoctorReport
    summary: MaintainDistillSummary

    @property
    def has_issues(self) -> bool:
        return self.doctor.has_issues

    @property
    def ok(self) -> bool:
        return not self.has_issues

    def to_dict(self) -> dict[str, Any]:
        if self.index_stats is not None:
            index_payload: dict[str, Any] = {
                "skipped": False,
                **self.index_stats.to_dict(),
            }
        else:
            si = self.doctor.search_index
            index_payload = {
                "skipped": True,
                "reason": "dry-run" if self.dry_run else "unavailable",
                "db_path": si.db_path,
                "exists": si.exists,
                "stale": si.stale,
                "missing_from_index": si.missing_from_index,
                "outdated_in_index": si.outdated_in_index,
                "extra_in_index": si.extra_in_index,
            }

        return {
            "ok": self.ok,
            "vault_root": self.vault_root,
            "dry_run": self.dry_run,
            "index": index_payload,
            "compact": self.compact.to_dict(),
            "doctor": self.doctor.to_dict(),
            "summary": {
                **self.summary.to_dict(),
                "needs_compact": self.doctor.memory_hygiene.needs_compact,
                "has_issues": self.has_issues,
                "warnings": list(self.doctor.warnings),
                "errors": list(self.doctor.errors),
            },
        }


def _merge_index_stats(first: IndexStats, second: IndexStats) -> IndexStats:
    """Combine pre-compact and post-compact incremental index stats cleanly."""
    return IndexStats(
        db_path=second.db_path,
        total_indexed=second.total_indexed,
        added=first.added + second.added,
        updated=first.updated + second.updated,
        removed=first.removed + second.removed,
        unchanged=second.unchanged,
    )


def _compute_distill_summary(
    config: VaultConfig,
    doctor_report: DoctorReport,
    *,
    exclude_paths: set[str] | None = None,
) -> MaintainDistillSummary:
    """Compute exact pending inbox, proposals, and distill work strictly read-only.

    Counts ALL unprocessed public inbox and stream notes (never truncated by
    a single distill packet's token budget).
    """
    inbox_pending = doctor_report.lint.inbox_count
    proposals_pending = doctor_report.lint.proposals_count
    excluded = exclude_paths or set()
    guard = PrivacyGuard(config)

    prev_hashes: dict[str, str] = {}
    last_distilled_at: str | None = None
    if doctor_report.config.runtime_state_outside_vault:
        try:
            state = _load_distill_state(config)
            prev_hashes = state["processed_hashes"]
            last_distilled_at = state["last_distilled_at"]
        except ConfigError:
            pass

    pending_inbox = 0
    pending_stream = 0
    for category, rel, digest, _body in _scan_public_sources(config, guard):
        if rel in excluded:
            continue
        if prev_hashes.get(rel) == digest:
            continue
        if category == "inbox":
            pending_inbox += 1
        elif category == "stream":
            pending_stream += 1

    return MaintainDistillSummary(
        inbox_pending=inbox_pending,
        proposals_pending=proposals_pending,
        distill_pending_inbox=pending_inbox,
        distill_pending_stream=pending_stream,
        distill_needed=(pending_inbox + pending_stream) > 0,
        last_distilled_at=last_distilled_at,
    )


def run_maintain(
    config: VaultConfig,
    *,
    dry_run: bool = False,
    probe_python: bool = True,
    now: datetime | None = None,
) -> MaintainReport:
    """Run deterministic maintenance: index -> compact -> doctor -> distill summary."""
    index_stats: IndexStats | None = None

    # 1. Refresh out-of-vault FTS5 index (zero writes in dry-run).
    if not dry_run:
        index_stats = index_vault(config)

    # 2. Lossless compaction (dry-run inspects without touching any file).
    try:
        compact_report = compact_vault(config, dry_run=dry_run, now=now)
    except (ConfigError, ValueError):
        if not dry_run:
            raise
        # In dry-run, let doctor surface the configuration/boundary error cleanly.
        compact_report = CompactReport(
            vault_root=str(config.vault_root.resolve()),
            archive_dir="",
            dry_run=True,
        )

    # Re-sync FTS5 incrementally if live compaction modified any mind file
    # (including crash-recovery trims with `changed=True`) or moved stream logs
    # so step 3 (`doctor`) verifies a fresh, non-stale index.
    compact_changed = (
        any(item.changed for item in compact_report.mind_results)
        or compact_report.total_moved_streams > 0
    )
    if not dry_run and index_stats is not None and compact_changed:
        post_stats = index_vault(config)
        index_stats = _merge_index_stats(index_stats, post_stats)

    # 3. Strictly read-only health & privacy audit.
    doctor_report = run_doctor(config, now=now, probe_python=probe_python)

    # 4. Read-only queue & distill readiness summary (in dry-run, exclude stream
    # files that compaction would move so dry-run matches live `distill_needed`).
    dry_excluded = set(compact_report.moved_files) if dry_run else None
    summary = _compute_distill_summary(config, doctor_report, exclude_paths=dry_excluded)

    return MaintainReport(
        vault_root=str(config.vault_root.resolve()),
        dry_run=dry_run,
        index_stats=index_stats,
        compact=compact_report,
        doctor=doctor_report,
        summary=summary,
    )


def format_maintain_report(report: MaintainReport) -> str:
    """Render a concise, ASCII/UTF-8 safe maintenance summary."""
    overall = "ISSUES FOUND" if report.has_issues else "OK"
    mode_tag = " [DRY RUN]" if report.dry_run else ""
    lines: list[str] = [
        f"Metis Maintain [{overall}]{mode_tag}",
        f"Vault: {report.vault_root}",
        "",
    ]

    # 1. Index
    if report.index_stats is not None:
        st = report.index_stats
        lines.append(
            f"1. FTS5 Index: synced {st.total_indexed} notes "
            f"(+{st.added} added, ~{st.updated} updated, -{st.removed} removed, ={st.unchanged} unchanged)"
        )
    else:
        si = report.doctor.search_index
        if not si.exists:
            lines.append("1. FTS5 Index: skipped (dry-run; index not built yet)")
        elif si.stale:
            lines.append(
                f"1. FTS5 Index: skipped (dry-run; stale: "
                f"missing={si.missing_from_index}, outdated={si.outdated_in_index}, extra={si.extra_in_index})"
            )
        else:
            lines.append("1. FTS5 Index: skipped (dry-run; currently in sync)")

    # 2. Compact
    cr = report.compact
    if cr.total_archived_entries > 0 or cr.total_moved_streams > 0:
        verb = "would archive" if report.dry_run else "archived"
        lines.append(
            f"2. Compaction: {verb} {cr.total_archived_entries} mind entry/entries, "
            f"{cr.total_moved_streams} old stream log(s) -> {cr.archive_dir}"
        )
    else:
        lines.append("2. Compaction: nothing to archive (within configured thresholds)")

    # 3. Doctor
    doc = report.doctor
    doc_status = "ISSUES FOUND" if doc.has_issues else "OK"
    lines.append(
        f"3. Doctor Audit [{doc_status}]: "
        f"{len(doc.errors)} error(s), {len(doc.warnings)} warning(s), "
        f"privacy_leaks={len(doc.search_index.privacy_leaks)}"
    )

    # 4. Distill & Queues
    sm = report.summary
    distill_flag = "YES" if sm.distill_needed else "no"
    lines.append("4. Queue & Distillation Summary:")
    lines.append(f"   - Inbox pending: {sm.inbox_pending}")
    lines.append(f"   - Proposals awaiting approval: {sm.proposals_pending}")
    lines.append(
        f"   - Distill needed: {distill_flag} "
        f"(pending sources: {sm.distill_pending_inbox} inbox, {sm.distill_pending_stream} stream; "
        f"last distilled: {sm.last_distilled_at or 'never'})"
    )

    if doc.warnings:
        lines.append("")
        lines.append("Warnings:")
        for warn in doc.warnings:
            lines.append(f"  - {warn}")

    if doc.errors:
        lines.append("")
        lines.append("Errors:")
        for err in doc.errors:
            lines.append(f"  - {err}")

    return "\n".join(lines)
