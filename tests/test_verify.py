"""Unit and edge-case tests for strictly read-only `metis verify`."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, load_config
from metis.handoff import upsert_handoff_card
from metis.tasks import create_task
from metis.verify import format_verify_report, run_verify


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        st = p.stat()
        snap[p.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns)
    return snap


class TestVerify(unittest.TestCase):
    def test_clean_vault_passes_and_is_strictly_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'CleanVault'\n")
            _write(vault / "wiki" / "architecture.md", "# Architecture\nDetails.\n")
            _write(
                vault / "mind" / "state.md",
                "---\nupdated: 2026-12-07\n---\n# Active State\n- Working on [[architecture]] and `wiki/architecture.md`.\n",
            )
            _write(vault / "mind" / "rules.md", "# User Rules\n- Keep stdlib only.\n")
            cfg = load_config(vault, require_file=True)
            upsert_handoff_card(
                cfg,
                session_id="sess1234",
                label="metis",
                body="- Next: review [[architecture]]",
                now=now - timedelta(days=1),
            )
            create_task(
                cfg,
                task_id="T-1",
                title="Active work",
                status="active",
                body="See [[architecture]].",
                now=now,
            )

            before = _snapshot_tree(vault)
            report = run_verify(cfg, now=now)
            after = _snapshot_tree(vault)

            self.assertEqual(before, after)
            self.assertFalse(report.has_issues)
            self.assertEqual(report.broken_references, ())
            self.assertEqual(report.closed_task_drift, ())
            self.assertEqual(report.stale_records, ())
            self.assertIn("Metis Verify [OK]", format_verify_report(report))

    def test_detects_broken_wikilinks_markdown_links_file_paths_and_task_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
            _write(vault / "wiki" / "valid.md", "# Valid\n")
            _write(
                vault / "mind" / "state.md",
                "---\nupdated: 2026-12-08\n---\n# Active State\n"
                "- Broken wiki: [[ghost-note]]\n"
                "- Broken md link: [Spec](02-projects/missing-spec.md)\n"
                "- Broken file path: `wiki/deleted-page.md`\n"
                "- Valid link: [[valid]] and [External](https://example.com)\n"
                "```markdown\n- Ignored fenced: [[inside-fence]] wiki/fenced.md\n```\n"
                "<!-- [[inside-comment]] -->\n",
            )
            _write(
                vault / "mind" / "decisions.md",
                "# Decisions\n- Referenced [[nonexistent-adr]]\n",
            )
            cfg = load_config(vault)
            create_task(
                cfg,
                task_id="T-2",
                title="Verify evidence refs",
                status="active",
                evidence_refs=("02-projects/missing-proof.md",),
                body="Needs [[missing-task-dep]]",
                now=now,
            )

            report = run_verify(cfg, now=now)
            self.assertTrue(report.has_issues)

            found = {(r.source, r.target, r.kind) for r in report.broken_references}
            self.assertIn(("mind/state.md", "ghost-note", "wikilink"), found)
            self.assertIn(("mind/state.md", "02-projects/missing-spec.md", "markdown_link"), found)
            self.assertIn(("mind/state.md", "wiki/deleted-page.md", "file_path"), found)
            self.assertIn(("mind/decisions.md", "nonexistent-adr", "wikilink"), found)
            self.assertIn(("tasks/T-2.md", "missing-task-dep", "wikilink"), found)
            self.assertIn(("tasks/T-2.md", "02-projects/missing-proof.md", "evidence_ref"), found)
            # Fenced / commented / valid links must not be flagged.
            targets = {r.target for r in report.broken_references}
            self.assertNotIn("inside-fence", targets)
            self.assertNotIn("inside-comment", targets)
            self.assertNotIn("valid", targets)

    def test_detects_closed_task_drift_and_ignores_checked_done_and_partial_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
            cfg = load_config(vault)
            create_task(cfg, task_id="T-1", title="Shipped task", status="done", now=now)
            create_task(cfg, task_id="T-2", title="Dropped task", status="cancelled", now=now)
            create_task(cfg, task_id="T-10", title="Still active", status="active", now=now)

            _write(
                vault / "mind" / "state.md",
                "---\nupdated: 2026-12-08\n---\n# Active State\n"
                "- Active: continue T-1 implementation\n"
                "- [x] T-1 already checked off\n"
                "- Working on T-10 right now\n"
                "- ~~T-2~~ struck through\n"
                "\n## Completed\n"
                "- T-1 finished in prior sprint\n",
            )
            upsert_handoff_card(
                cfg,
                session_id="abcd1234",
                label="metis",
                body="- Done: T-1 merged\n- Next: follow up on T-2\n- Active: T-10",
                now=now,
            )

            report = run_verify(cfg, now=now)
            self.assertTrue(report.has_issues)
            drift_pairs = {(d.task_id, d.task_status, d.source) for d in report.closed_task_drift}
            self.assertEqual(
                drift_pairs,
                {
                    ("T-1", "done", "mind/state.md"),
                    ("T-2", "cancelled", "mind/handoff.md"),
                },
            )

    def test_detects_stale_handoff_and_state_with_config_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
            _write(vault / CONFIG_FILENAME, "[verify]\nstale_days = 7\n")
            state_path = _write(vault / "mind" / "state.md", "# Active State\n- Old focus item\n")
            old_ts = (now - timedelta(days=10)).timestamp()
            os.utime(state_path, (old_ts, old_ts))

            cfg = load_config(vault, require_file=True)
            self.assertEqual(cfg.verify.stale_days, 7)

            upsert_handoff_card(
                cfg,
                session_id="old12345",
                label="metis",
                body="- Next: stale task",
                now=now - timedelta(days=9),
            )

            report = run_verify(cfg, now=now)
            self.assertTrue(report.has_issues)
            self.assertEqual(report.stale_days_threshold, 7)
            stale_by_path = {r.path: r for r in report.stale_records}
            self.assertIn("mind/state.md", stale_by_path)
            self.assertIn("mind/handoff.md", stale_by_path)
            self.assertEqual(stale_by_path["mind/handoff.md"].source_of_timestamp, "handoff_card")
            self.assertEqual(stale_by_path["mind/state.md"].source_of_timestamp, "mtime")

            # Overriding threshold to 30 days clears staleness.
            report_relaxed = run_verify(cfg, stale_days=30, now=now)
            self.assertEqual(report_relaxed.stale_records, ())

    def test_privacy_hard_boundary_never_leaks_private_paths_or_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
            _write(vault / CONFIG_FILENAME, '[privacy]\nexclude_paths = ["secret-area"]\n')
            _write(vault / "private" / "diary.md", "# Private\n- [[private-broken-link]]\n")
            _write(vault / "secret-area" / "notes.md", "# Excluded\n- [[excluded-broken]]\n")
            _write(
                vault / "mind" / "profile.md",
                "---\nvisibility: private\n---\n# Secret Profile\n- [[secret-profile-broken]]\n",
            )
            _write(
                vault / "mind" / "state.md",
                "---\nupdated: 2026-12-08\n---\n# Active State\n"
                "- Mentioning T-PRIV and [[private/diary]] and `secret-area/notes.md`\n",
            )

            cfg = load_config(vault, require_file=True)
            create_task(
                cfg,
                task_id="T-PRIV",
                title="Private closed task",
                status="done",
                visibility="private",
                body="Has [[broken-private-task-link]]",
                now=now,
            )

            report = run_verify(cfg, now=now)
            payload_json = json.dumps(report.to_dict(), ensure_ascii=False)
            human_out = format_verify_report(report)

            self.assertFalse(report.has_issues)
            for forbidden in (
                "private/diary",
                "secret-area",
                "private-broken-link",
                "excluded-broken",
                "secret-profile-broken",
                "broken-private-task-link",
                "T-PRIV",
                "Private closed task",
            ):
                self.assertNotIn(forbidden, payload_json)
                self.assertNotIn(forbidden, human_out)

    def test_cli_verify_human_json_exit_codes_and_cp1252_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'VerifyCLI'\n")
            _write(
                vault / "mind" / "state.md",
                "---\nupdated: 2026-12-08\n---\n# Active State\n- Türkçe link: [[kayıp-not-ğşüöçıİ]]\n",
            )

            out_json = io.StringIO()
            with redirect_stdout(out_json):
                rc_json = cli_main(["verify", "--vault", str(vault), "--strict", "--json"])
            self.assertEqual(rc_json, 1)
            data = json.loads(out_json.getvalue())
            self.assertFalse(data["ok"])
            self.assertEqual(data["counts"]["broken_references"], 1)

            # Reject mutually exclusive --human and --json with exit code 2.
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_err = cli_main(["verify", "--vault", str(vault), "--human", "--json"])
            self.assertEqual(rc_err, 2)

            # Windows cp1252 stdout safety with Turkish characters.
            raw_bytes = io.BytesIO()
            cp1252_stream = io.TextIOWrapper(raw_bytes, encoding="cp1252", errors="strict")
            with mock.patch("sys.stdout", cp1252_stream):
                rc_human = cli_main(["verify", "--vault", str(vault), "--human"])
            cp1252_stream.flush()
            self.assertEqual(rc_human, 1)

    def test_verify_ignores_mind_archive_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'VerifyArchiveIgnore'\n")
            _write(vault / "wiki" / "index.md", "- [[guide]]\n")
            _write(vault / "wiki" / "guide.md", "# Guide\nCurrent doc.\n")
            _write(
                vault / "mind" / "state.md",
                "---\nupdated: 2026-12-09\n---\n# Active State\n- Active work on [[guide]].\n",
            )
            cfg = load_config(vault, require_file=True)
            upsert_handoff_card(
                cfg,
                session_id="cur00001",
                label="claude",
                body="- Fresh card referencing [[guide]]",
                now=now - timedelta(days=1),
            )
            create_task(cfg, task_id="T-OLD", title="Closed historical task", status="done", now=now)

            # Seed old monthly archive files under mind/archive/ with broken links, old dates, and closed task mentions.
            old_ts = (now - timedelta(days=365)).timestamp()
            archived_handoff = _write(
                vault / "mind" / "archive" / "handoff-2025-01.md",
                "# Archive — mind/handoff.md (2025-01)\n\n"
                "## 2025-01-01 09:00 · claude · old00001\n"
                "- Broken [[archived-ghost]]\n"
                "- Active: continue T-OLD\n",
            )
            archived_state = _write(
                vault / "mind" / "archive" / "state-2025-01.md",
                "# Archive — mind/state.md (2025-01)\n\n"
                "- Old [Spec](02-projects/deleted-spec.md)\n"
                "- Continue T-OLD\n",
            )
            archived_memory = _write(
                vault / "mind" / "archive" / "memory-2025-01.md",
                "# Archive — mind/memory.md (2025-01)\n\n- Old ref `wiki/removed-fact.md`\n",
            )
            archived_decisions = _write(
                vault / "mind" / "archive" / "decisions-2025-01.md",
                "# Archive — mind/decisions.md (2025-01)\n\n- Old [[archived-adr]]\n",
            )
            for p in (archived_handoff, archived_state, archived_memory, archived_decisions):
                os.utime(p, (old_ts, old_ts))

            report = run_verify(cfg, now=now)
            self.assertFalse(report.has_issues)
            self.assertEqual(report.broken_references, ())
            self.assertEqual(report.closed_task_drift, ())
            self.assertEqual(report.stale_records, ())
            self.assertEqual(report.scanned_files, 3)  # state.md, handoff.md, tasks/T-OLD.md only


if __name__ == "__main__":
    unittest.main()
