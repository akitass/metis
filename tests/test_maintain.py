"""Unit tests for deterministic `metis maintain` (index -> compact -> doctor -> distill summary)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.distill import collect_distill_bundle, mark_distilled, record_prepared_packet
from metis.hooks import setup_vault_hooks
from metis.maintain import format_maintain_report, run_maintain


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, str]]:
    if not root.exists():
        return {}
    snap: dict[str, tuple[str, int, str]] = {".": ("dir", 0, "")}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        if item.is_dir():
            snap[rel] = ("dir", 0, "")
        else:
            raw = item.read_bytes()
            snap[rel] = ("file", len(raw), hashlib.sha256(raw).hexdigest())
    return snap


class TestMaintain(unittest.TestCase):
    def test_maintain_dry_run_makes_zero_disk_or_db_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "[vault]\nname = 'DryMaintain'\n[compact]\nstate_max_entries = 1\nstream_keep_days = 7\n",
            )
            _write(vault / "wiki" / "index.md", "- [[guide]]\n")
            _write(vault / "wiki" / "guide.md", "# Guide\nInfo.\n")
            _write(vault / "mind" / "state.md", "# Active State\n\n- Old 1\n- Current 2\n")
            _write(vault / "mind" / "proposals.md", "- [ ] `[profile]` Prefer short replies\n")
            _write(vault / "01-inbox" / "clip.md", "# Clip\nPending note.\n")
            _write(vault / "stream" / "2020-01-01-dev.md", "# Stream\n- Old trace\n")
            _write(vault / "stream" / "2099-01-01-dev.md", "# Stream\n- Recent trace\n")
            _write(vault / "private" / "secret.md", "# Secret\nMust stay excluded.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)

                # Phase 1: DB doesn't exist yet -> `--dry-run` touches ZERO files in vault or state_dir!
                snap_vault_1 = _snapshot_tree(vault)
                snap_state_1 = _snapshot_tree(state_dir)

                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli_main(
                        [
                            "maintain",
                            "--vault",
                            str(vault),
                            "--dry-run",
                            "--no-python-probe",
                            "--strict",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(_snapshot_tree(vault), snap_vault_1)
                self.assertEqual(_snapshot_tree(state_dir), snap_state_1)
                self.assertFalse(state_dir.exists())

                data = json.loads(out.getvalue())
                self.assertTrue(data["ok"])
                self.assertTrue(data["dry_run"])
                self.assertTrue(data["index"]["skipped"])
                self.assertEqual(data["index"]["reason"], "dry-run")
                self.assertTrue(data["compact"]["dry_run"])
                self.assertEqual(data["compact"]["total_archived_entries"], 1)
                self.assertEqual(data["compact"]["total_moved_streams"], 1)
                self.assertEqual(data["summary"]["inbox_pending"], 1)
                self.assertEqual(data["summary"]["proposals_pending"], 1)
                self.assertTrue(data["summary"]["distill_needed"])
                self.assertEqual(data["summary"]["distill_pending_inbox"], 1)
                self.assertEqual(data["summary"]["distill_pending_stream"], 1)

                # Phase 2: Index exists and is stale -> `--dry-run` STILL touches zero bytes/mtimes!
                setup_vault_hooks(
                    vault,
                    adapters=("codex",),
                    python_cmd=sys.executable,
                    sync_index=True,
                    require_config=True,
                )
                _write(vault / "01-inbox" / "clip2.md", "# Clip 2\nStale now.\n")
                snap_vault_2 = _snapshot_tree(vault)
                snap_state_2 = _snapshot_tree(state_dir)
                db_mtime_before = cfg.search_db_path.stat().st_mtime_ns

                report_dry = run_maintain(
                    cfg,
                    dry_run=True,
                    probe_python=False,
                    now=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
                )
                self.assertTrue(report_dry.ok)
                self.assertEqual(_snapshot_tree(vault), snap_vault_2)
                self.assertEqual(_snapshot_tree(state_dir), snap_state_2)
                self.assertEqual(cfg.search_db_path.stat().st_mtime_ns, db_mtime_before)
                self.assertIn("[DRY RUN]", format_maintain_report(report_dry))

    def test_maintain_live_pipeline_syncs_compacts_audits_and_tracks_distill_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "Türkçe Kasa"
            state_dir = Path(tmp) / "Türkçe State"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[vault]",
                        "name = 'Türkçe — Bakım'",
                        "language = 'tr'",
                        "[paths]",
                        "mind = 'brain'",
                        "stream = 'journal'",
                        "wiki = 'kb'",
                        "inbox = 'drop'",
                        "archive = 'old'",
                        "private = 'gizli'",
                        "[compact]",
                        "state_max_entries = 1",
                        "stream_keep_days = 7",
                    ]
                ),
            )
            _write(vault / "kb" / "index.md", "- [[konu]]\n")
            _write(vault / "kb" / "konu.md", "# Konu\nTürkçe içerik ğşüöçıİ.\n")
            _write(vault / "brain" / "state.md", "# Active State\n\n- Eski odak 1\n- Güncel odak 2\n")
            _write(vault / "brain" / "proposals.md", "- [ ] `[decisions]` Karar önerisi\n")
            _write(vault / "drop" / "fikir.md", "# Fikir\nYeni not.\n")
            _write(vault / "drop" / "sakli.md", "---\nvisibility: private\n---\n# Saklı\n")
            _write(vault / "gizli" / "ozel.md", "# Özel\nMahrem.\n")
            _write(vault / "journal" / "2020-01-01-dev.md", "# Stream\n- Eski kayıt\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                setup_vault_hooks(
                    vault,
                    adapters=("antigravity",),
                    python_cmd=sys.executable,
                    sync_index=False,
                    require_config=True,
                )
                cfg = load_config(vault, require_file=True)

                report = run_maintain(
                    cfg,
                    dry_run=False,
                    probe_python=True,
                    now=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
                )
                self.assertTrue(report.ok)
                # Index built AND refreshed after compaction so doctor sees zero staleness and zero leaks!
                self.assertIsNotNone(report.index_stats)
                self.assertFalse(report.doctor.search_index.stale)
                self.assertEqual(report.doctor.search_index.privacy_leaks, ())
                # Compaction archived overflowing state entry and old stream log into custom mind/archive.
                self.assertEqual(report.compact.archive_dir, "brain/archive")
                self.assertEqual(report.compact.total_archived_entries, 1)
                self.assertEqual(report.compact.total_moved_streams, 1)
                self.assertFalse((vault / "journal" / "2020-01-01-dev.md").exists())
                self.assertFalse((vault / "old").exists())
                # Privacy respected: only public `drop/fikir.md` counted (not `drop/sakli.md` or `gizli/ozel.md`).
                self.assertEqual(report.summary.inbox_pending, 1)
                self.assertEqual(report.summary.proposals_pending, 1)
                self.assertTrue(report.summary.distill_needed)

                # Once distill cursor catches up, `distill_needed` becomes False!
                record_prepared_packet(cfg, collect_distill_bundle(cfg))
                mark_distilled(cfg)
                report2 = run_maintain(
                    cfg,
                    dry_run=False,
                    probe_python=False,
                    now=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
                )
                self.assertTrue(report2.ok)
                self.assertFalse(report2.summary.distill_needed)

                # Non-reconfigurable cp1252 stdout never crashes on Turkish text.
                class _StrictCp1252:
                    encoding = "cp1252"

                    def __init__(self) -> None:
                        self.chunks: list[str] = []

                    def write(self, text: str) -> int:
                        text.encode("cp1252", errors="strict")
                        self.chunks.append(text)
                        return len(text)

                    def flush(self) -> None:
                        pass

                stream = _StrictCp1252()
                with mock.patch("sys.stdout", stream):
                    rc_cp = cli_main(["maintain", "--vault", str(vault), "--no-python-probe"])
                self.assertEqual(rc_cp, 0)
                self.assertIn("Metis Maintain [OK]", "".join(stream.chunks))

    def test_maintain_exit_codes_for_issues_and_strict_missing_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "broken-vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'BrokenVault'\n")
            _write(vault / "wiki" / "index.md", "- [[exists]]\n")
            _write(vault / "wiki" / "exists.md", "# Exists\nBroken [[missing-target]] link.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli_main(["maintain", "--vault", str(vault), "--no-python-probe", "--json"])
                self.assertEqual(rc, 1)
                data = json.loads(out.getvalue())
                self.assertFalse(data["ok"])
                self.assertTrue(data["summary"]["has_issues"])

            # `--strict` with missing config.toml exits 2.
            empty = Path(tmp) / "no-config"
            empty.mkdir()
            err = io.StringIO()
            with redirect_stderr(err):
                rc_strict = cli_main(["maintain", "--vault", str(empty), "--strict"])
            self.assertEqual(rc_strict, 2)
            self.assertIn("error:", err.getvalue())

    def test_maintain_bug_hunter_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Dry-run catches ValueError from private compact_archive_dir cleanly via doctor (no crash).
            priv_arch_vault = Path(tmp) / "priv-arch"
            state_dir = Path(tmp) / "state"
            _write(
                priv_arch_vault / CONFIG_FILENAME,
                "[vault]\nname = 'PrivArch'\n[privacy]\nexclude_paths = ['mind/archive']\n",
            )
            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg_pa = load_config(priv_arch_vault, require_file=True)
                rep_pa = run_maintain(cfg_pa, dry_run=True, probe_python=False)
                self.assertFalse(rep_pa.ok)
                self.assertTrue(rep_pa.doctor.memory_hygiene.has_issues)

            # 2. Post-compact FTS5 refresh runs even when compact trims already-archived entries (`archived==0, changed==True`).
            crash_vault = Path(tmp) / "crash-recover"
            state_dir_2 = Path(tmp) / "state2"
            _write(
                crash_vault / CONFIG_FILENAME,
                "[vault]\nname = 'CrashRec'\n[compact]\nstate_max_entries = 1\n",
            )
            state_content = "# Active State\n\n- Old entry 1\n- Current entry 2\n"
            _write(crash_vault / "mind" / "state.md", state_content)
            # First run compact to populate archive with exact fingerprint marker, then restore pre-trim state.md.
            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir_2)}):
                cfg_cr = load_config(crash_vault, require_file=True)
                from metis.compact import compact_vault

                compact_vault(cfg_cr, dry_run=False)
                _write(crash_vault / "mind" / "state.md", state_content)

                rep_cr = run_maintain(cfg_cr, dry_run=False, probe_python=False)
                self.assertTrue(rep_cr.ok)
                self.assertEqual(rep_cr.compact.total_archived_entries, 0)
                self.assertTrue(any(m.changed for m in rep_cr.compact.mind_results))
                self.assertFalse(rep_cr.doctor.search_index.stale)

            # 3. `distill_pending_inbox` & `distill_pending_stream` count ALL pending files (not truncated by token budget),
            #    and `--dry-run` excludes old stream logs that compact will archive so dry-run matches live `distill_needed`.
            big_vault = Path(tmp) / "big-queue"
            state_dir_3 = Path(tmp) / "state3"
            _write(
                big_vault / CONFIG_FILENAME,
                "[vault]\nname = 'BigQueue'\n[retrieval]\nmax_tokens = 200\n[compact]\nstream_keep_days = 7\n",
            )
            big_text = "knowledge synthesis note " * 400
            for idx in range(4):
                _write(big_vault / "01-inbox" / f"note-{idx}.md", f"# Note {idx}\n{big_text}\n")
            _write(big_vault / "stream" / "2026-12-06-dev.md", "# Recent\n- Today\n")
            _write(big_vault / "stream" / "2020-01-01-dev.md", "# Old\n- Archived by compact\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir_3)}):
                cfg_big = load_config(big_vault, require_file=True)
                fixed_now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
                rep_dry = run_maintain(cfg_big, dry_run=True, probe_python=False, now=fixed_now)
                self.assertEqual(rep_dry.summary.distill_pending_inbox, 4)
                # Old 2020 stream excluded from dry-run pending count because compact will move it!
                self.assertEqual(rep_dry.summary.distill_pending_stream, 1)

                rep_live = run_maintain(cfg_big, dry_run=False, probe_python=False, now=fixed_now)
                self.assertEqual(rep_live.summary.distill_pending_inbox, 4)
                self.assertEqual(rep_live.summary.distill_pending_stream, 1)


if __name__ == "__main__":
    unittest.main()
