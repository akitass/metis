"""Unit and edge-case tests for lossless verbatim vault compaction."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.compact import compact_vault, format_compact_report
from metis.config import CONFIG_FILENAME, load_config


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class TestCompact(unittest.TestCase):
    def test_compacts_bullet_entries_verbatim_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nstate_max_entries = 3\nmemory_max_entries = 2\ndecisions_max_entries = 2\n",
            )
            bullets = [
                "- Entry 1: oldest item with Turkish chars ğ ş ü ö ç ı İ\n  indented continuation line",
                "* Entry 2: asterisk item\n  ```python\n  - nested fake bullet inside fence\n  ```",
                "- Entry 3: middle item",
                "- Entry 4: recent item",
                "- Entry 5: newest item",
            ]
            _write(
                vault / "mind" / "state.md",
                "---\ntags: [state]\n---\n# Active State\n\n<!-- header -->\n\n"
                + "\n".join(bullets)
                + "\n",
            )

            cfg = load_config(vault, require_file=True)
            r1 = compact_vault(cfg)
            self.assertEqual(r1.total_archived_entries, 2)
            self.assertEqual(len(r1.mind_results), 1)
            res = r1.mind_results[0]
            self.assertEqual(res.file, "mind/state.md")
            self.assertEqual(res.archive_file, "04-archive/compacted/state-archive.md")
            self.assertEqual(res.total_entries, 5)
            self.assertEqual(res.archived_entries, 2)
            self.assertEqual(res.kept_entries, 3)
            self.assertEqual(res.already_archived, 0)
            self.assertTrue(res.changed)

            main_text = cfg.state_file.read_text(encoding="utf-8")
            self.assertIn("---\ntags: [state]\n---", main_text)
            self.assertIn("# Active State", main_text)
            self.assertNotIn("Entry 1", main_text)
            self.assertNotIn("Entry 2", main_text)
            self.assertIn("Entry 3", main_text)
            self.assertIn("Entry 4", main_text)
            self.assertIn("Entry 5", main_text)

            archive_path = cfg.compact_archive_dir / "state-archive.md"
            archive_text = archive_path.read_text(encoding="utf-8")
            self.assertEqual(archive_text.count("<!-- metis-entry:"), 2)
            self.assertIn("Entry 1: oldest item with Turkish chars ğ ş ü ö ç ı İ", archive_text)
            self.assertIn("indented continuation line", archive_text)
            self.assertIn("- nested fake bullet inside fence", archive_text)

            # Re-running produces zero changes and zero duplicates.
            r2 = compact_vault(cfg)
            self.assertEqual(r2.total_archived_entries, 0)
            self.assertFalse(r2.mind_results[0].changed)
            self.assertEqual(archive_path.read_text(encoding="utf-8"), archive_text)

            # Simulate crash recovery: re-add Entry 1+2 back into state.md while archive already has markers.
            _write(
                cfg.state_file,
                "# Active State\n\n" + "\n".join(bullets) + "\n",
            )
            r3 = compact_vault(cfg)
            self.assertEqual(r3.mind_results[0].archived_entries, 0)
            self.assertEqual(r3.mind_results[0].already_archived, 2)
            self.assertEqual(archive_path.read_text(encoding="utf-8"), archive_text)

    def test_compacts_h2_sections_ignoring_fenced_headings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\ndecisions_max_entries = 2\n",
            )
            content = "\n".join(
                [
                    "# Decisions",
                    "",
                    "```markdown",
                    "## Fake heading inside preamble code block",
                    "```",
                    "",
                    "## 2026-10-01 Decision One",
                    "### Context",
                    "Use stdlib only.",
                    "```python",
                    "## Fake heading inside entry 1 code block",
                    "```",
                    "",
                    "## 2026-11-01 Decision Two",
                    "Keep index outside vault.",
                    "",
                    "## 2026-12-01 Decision Three",
                    "Support UTF-8 everywhere: ğ ş ü ö ç ı İ.",
                    "",
                ]
            )
            _write(vault / "mind" / "decisions.md", content)

            cfg = load_config(vault, require_file=True)
            report = compact_vault(cfg)
            self.assertEqual(report.total_archived_entries, 1)
            res = report.mind_results[0]
            self.assertEqual(res.total_entries, 3)
            self.assertEqual(res.archived_entries, 1)
            self.assertEqual(res.kept_entries, 2)

            kept_text = cfg.decisions_file.read_text(encoding="utf-8")
            self.assertIn("## Fake heading inside preamble code block", kept_text)
            self.assertNotIn("## 2026-10-01 Decision One", kept_text)
            self.assertIn("## 2026-11-01 Decision Two", kept_text)
            self.assertIn("## 2026-12-01 Decision Three", kept_text)

            archive_text = (cfg.compact_archive_dir / "decisions-archive.md").read_text(encoding="utf-8")
            self.assertIn("## 2026-10-01 Decision One", archive_text)
            self.assertIn("### Context", archive_text)
            self.assertIn("## Fake heading inside entry 1 code block", archive_text)

    def test_crash_safety_archive_failure_leaves_main_file_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[compact]\nmemory_max_entries = 1\n")
            original = "# Memory\n\n- Fact A\n- Fact B\n- Fact C\n"
            _write(vault / "mind" / "memory.md", original)
            cfg = load_config(vault, require_file=True)

            with mock.patch("metis.compact.atomic_write_text", side_effect=OSError("io failure")):
                with self.assertRaises(OSError):
                    compact_vault(cfg)

            self.assertEqual(cfg.memory_file.read_text(encoding="utf-8"), original)

    def test_stream_compaction_moves_old_keeps_new_and_handles_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[compact]\nstream_keep_days = 14\n")
            now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
            # Cutoff = 2026-12-01 (< cutoff moved, >= cutoff kept).
            old1 = _write(vault / "stream" / "2026-11-20-dev.md", "# Old\n- line 1 (ğ ş ü)\n")
            old_dup = _write(vault / "stream" / "2026-11-10-dup.md", "# Dup\n- same content\n")
            old_diff = _write(
                vault / "stream" / "2026-11-05-diff.md",
                "# Diff\n- already archived\n- brand new line\n",
            )
            boundary = _write(vault / "stream" / "2026-12-01-dev.md", "# Boundary\n- keep me\n")
            recent = _write(vault / "stream" / "2026-12-14-dev.md", "# Recent\n- keep me\n")
            non_dated = _write(vault / "stream" / "notes.md", "# General stream notes\n")
            bad_date = _write(vault / "stream" / "2026-02-30-invalid.md", "# Bad calendar date\n")

            cfg = load_config(vault, require_file=True)
            dest_stream = cfg.compact_archive_dir / "stream"
            _write(dest_stream / "2026-11-10-dup.md", "# Dup\n- same content\n")
            _write(dest_stream / "2026-11-05-diff.md", "# Diff\n- already archived\n")

            report = compact_vault(cfg, now=now)
            self.assertEqual(report.total_moved_streams, 3)
            self.assertEqual(
                set(report.moved_files),
                {
                    "stream/2026-11-05-diff.md",
                    "stream/2026-11-10-dup.md",
                    "stream/2026-11-20-dev.md",
                },
            )
            self.assertEqual(
                set(report.kept_files),
                {
                    "stream/2026-02-30-invalid.md",
                    "stream/2026-12-01-dev.md",
                    "stream/2026-12-14-dev.md",
                    "stream/notes.md",
                },
            )

            self.assertFalse(old1.exists())
            self.assertFalse(old_dup.exists())
            self.assertFalse(old_diff.exists())
            self.assertTrue(boundary.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(non_dated.exists())
            self.assertTrue(bad_date.exists())

            self.assertEqual(
                (dest_stream / "2026-11-20-dev.md").read_text(encoding="utf-8"),
                "# Old\n- line 1 (ğ ş ü)\n",
            )
            self.assertEqual(
                (dest_stream / "2026-11-10-dup.md").read_text(encoding="utf-8"),
                "# Dup\n- same content\n",
            )
            merged_diff = (dest_stream / "2026-11-05-diff.md").read_text(encoding="utf-8")
            self.assertEqual(merged_diff.count("- already archived"), 1)
            self.assertEqual(merged_diff.count("- brand new line"), 1)

    def test_stream_crash_during_write_preserves_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
            old_stream = _write(vault / "stream" / "2020-01-01-dev.md", "# Ancient\n- keep safe\n")
            cfg = load_config(vault)

            with mock.patch("metis.compact.atomic_write_bytes", side_effect=OSError("write err")):
                with self.assertRaises(OSError):
                    compact_vault(cfg, now=now)

            self.assertTrue(old_stream.exists())

    def test_dry_run_makes_zero_filesystem_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[compact]\nstate_max_entries = 1\nstream_keep_days = 7\n")
            state_orig = "# State\n\n- Old\n- New\n"
            _write(vault / "mind" / "state.md", state_orig)
            old_stream = _write(vault / "stream" / "2020-01-01-dev.md", "# Old stream\n")
            cfg = load_config(vault, require_file=True)

            report = compact_vault(cfg, dry_run=True)
            self.assertTrue(report.dry_run)
            self.assertEqual(report.total_archived_entries, 1)
            self.assertEqual(report.total_moved_streams, 1)
            self.assertTrue(report.mind_results[0].changed)
            self.assertEqual(cfg.state_file.read_text(encoding="utf-8"), state_orig)
            self.assertTrue(old_stream.exists())
            self.assertFalse(cfg.compact_archive_dir.exists())

    def test_privacy_boundary_skips_private_mind_and_stream_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[compact]\nstate_max_entries = 1\nstream_keep_days = 7\n")
            priv_state = "---\nvisibility: private\n---\n# Private State\n\n- S1\n- S2\n- S3\n"
            _write(vault / "mind" / "state.md", priv_state)
            priv_stream = _write(
                vault / "stream" / "2020-01-01-secret.md",
                "---\nvisibility: private\n---\n# Secret stream\n",
            )
            cfg = load_config(vault, require_file=True)

            report = compact_vault(cfg)
            self.assertEqual(report.total_archived_entries, 0)
            self.assertEqual(report.total_moved_streams, 0)
            self.assertEqual(cfg.state_file.read_text(encoding="utf-8"), priv_state)
            self.assertTrue(priv_stream.exists())
            self.assertFalse((cfg.compact_archive_dir / "state-archive.md").exists())

            # Private compact_archive_dir must fail closed.
            _write(
                vault / CONFIG_FILENAME,
                '[privacy]\nexclude_paths = ["04-archive/compacted"]\n',
            )
            cfg_priv_arch = load_config(vault, require_file=True)
            with self.assertRaises(ValueError):
                compact_vault(cfg_priv_arch)

    def test_custom_config_paths_and_cli_dry_run_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[paths]",
                        'mind = "brain"',
                        'stream = "logs"',
                        'archive = "old"',
                        "[mind_files]",
                        'state = "now.md"',
                        "[compact]",
                        "state_max_entries = 2",
                        "stream_keep_days = 10",
                        'archive_subdir = "vault-history"',
                    ]
                ),
            )
            _write(vault / "brain" / "now.md", "# Now\n\n- A\n- B\n- C\n")
            _write(vault / "logs" / "2020-01-01-dev.md", "# Old log\n")

            buf_dry = io.StringIO()
            with redirect_stdout(buf_dry):
                rc_dry = cli_main(["compact", "--vault", str(vault), "--strict", "--dry-run", "--json"])
            self.assertEqual(rc_dry, 0)
            d_dry = json.loads(buf_dry.getvalue())
            self.assertTrue(d_dry["dry_run"])
            self.assertEqual(d_dry["archive_dir"], "old/vault-history")
            self.assertEqual(d_dry["total_archived_entries"], 1)
            self.assertEqual(d_dry["total_moved_streams"], 1)
            self.assertFalse((vault / "old" / "vault-history").exists())

            buf_run = io.StringIO()
            with redirect_stdout(buf_run):
                rc_run = cli_main(["compact", "--vault", str(vault), "--strict", "--json"])
            self.assertEqual(rc_run, 0)
            d_run = json.loads(buf_run.getvalue())
            self.assertFalse(d_run["dry_run"])
            self.assertTrue((vault / "old" / "vault-history" / "now-archive.md").is_file())
            self.assertTrue((vault / "old" / "vault-history" / "logs" / "2020-01-01-dev.md").is_file())

    def test_duplicate_bullets_subheadings_unindented_fences_and_stream_code_fences(self) -> None:
        from metis.lint import run_lint

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nstate_max_entries = 1\nmemory_max_entries = 2\nstream_keep_days = 5\n",
            )
            # 1) Duplicate identical bullets in the SAME batch must BOTH be archived losslessly.
            _write(
                vault / "mind" / "state.md",
                "# Active State\n\n- Checked CI\n- Checked CI\n- Current Focus\n",
            )
            # 2) Mixed ### subheadings & unindented code fences must NOT be swallowed or skip bullets.
            _write(
                vault / "mind" / "memory.md",
                "\n".join(
                    [
                        "# Memory",
                        "",
                        "- Bullet 1",
                        "### Section 2",
                        "- Bullet 2",
                        "```python",
                        "x = 1",
                        "```",
                        "- Bullet 3",
                        "",
                    ]
                ),
            )
            # 3) Stream collision containing fenced code blocks with [[example]] must remain lossless
            #    and not break `metis doctor` (run_lint).
            dest_stream = vault / "04-archive" / "compacted" / "stream" / "2026-11-01-dev.md"
            _write(
                dest_stream,
                "# Stream\n```md\n[[old-example]]\n```\n- Done\n",
            )
            _write(
                vault / "stream" / "2026-11-01-dev.md",
                "# Stream Alt\n\n```md\n[[new-example]]\n```\n\n- Done\n",
            )

            cfg = load_config(vault, require_file=True)
            report = compact_vault(cfg, now=datetime(2026, 12, 15, tzinfo=timezone.utc))

            state_res = next(r for r in report.mind_results if r.file == "mind/state.md")
            self.assertEqual(state_res.archived_entries, 2)
            state_archive = (cfg.compact_archive_dir / "state-archive.md").read_text(encoding="utf-8")
            self.assertEqual(state_archive.count("- Checked CI"), 2)
            self.assertIn("- Current Focus", cfg.state_file.read_text(encoding="utf-8"))

            mem_text = cfg.memory_file.read_text(encoding="utf-8")
            self.assertNotIn("- Bullet 1", mem_text)
            self.assertIn("### Section 2", mem_text)
            self.assertIn("- Bullet 2", mem_text)
            self.assertIn("```python\nx = 1\n```", mem_text)
            self.assertIn("- Bullet 3", mem_text)

            merged_stream = dest_stream.read_text(encoding="utf-8")
            self.assertIn("[[old-example]]", merged_stream)
            self.assertIn("[[new-example]]", merged_stream)
            self.assertEqual(merged_stream.count("```"), 4)  # Both fences cleanly closed!

            # Running lint after compact reports ZERO broken wikilinks!
            lint_report = run_lint(cfg)
            self.assertFalse(lint_report.has_issues)

    def test_char_cap_compacts_bullet_and_h2_never_splits_and_keeps_at_least_one_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[compact]",
                        "state_max_entries = 20",
                        "state_max_chars = 130",
                        "decisions_max_entries = 50",
                        "decisions_max_chars = 120",
                        "memory_max_entries = 2",
                        "memory_max_chars = 0",
                    ]
                )
                + "\n",
            )
            # 1) Bullet mode: total_entries (3) <= state_max_entries (20), yet chars exceed 130.
            #    Entry 3 alone is > 130 chars -> archives entries 1 & 2 losslessly, keeps entry 3 intact!
            e1 = "- Old bullet 1 with detail line\n  continuation line 1"
            e2 = "- Old bullet 2 with detail line\n  continuation line 2"
            e3 = "- Newest giant bullet that by itself exceeds the 130 char limit " + ("x" * 90)
            _write(
                vault / "mind" / "state.md",
                "# Active State\n\n" + "\n".join([e1, e2, e3]) + "\n",
            )

            # 2) H2 mode: total_entries (3) <= decisions_max_entries (50), yet chars exceed 120.
            _write(
                vault / "mind" / "decisions.md",
                "\n".join(
                    [
                        "# Decisions",
                        "",
                        "## 2026-10-01 First",
                        "Long rationale one " + ("a" * 60),
                        "",
                        "## 2026-11-01 Second",
                        "Long rationale two " + ("b" * 60),
                        "",
                        "## 2026-12-01 Third",
                        "Short three.",
                        "",
                    ]
                ),
            )

            # 3) memory_max_chars = 0 disables char cap: even a huge file with 2 entries is untouched
            #    when memory_max_entries = 2.
            big_mem = "# Memory\n\n- Fact 1 " + ("m" * 300) + "\n- Fact 2 " + ("n" * 300) + "\n"
            _write(vault / "mind" / "memory.md", big_mem)

            cfg = load_config(vault, require_file=True)

            # Dry-run verifies zero disk writes and accurate char counts.
            dry = compact_vault(cfg, dry_run=True)
            dry_state = next(r for r in dry.mind_results if r.file == "mind/state.md")
            self.assertTrue(dry_state.changed)
            self.assertEqual(dry_state.archived_entries, 2)
            self.assertEqual(dry_state.kept_entries, 1)
            self.assertGreater(dry_state.current_chars, 130)
            self.assertGreater(dry_state.kept_chars, 130)  # Never dropped or sliced last giant entry!
            self.assertEqual(dry_state.max_chars, 130)
            self.assertFalse(cfg.compact_archive_dir.exists())

            # Live run archives oldest complete blocks cleanly.
            live = compact_vault(cfg, dry_run=False)
            state_res = next(r for r in live.mind_results if r.file == "mind/state.md")
            self.assertTrue(state_res.changed)
            self.assertEqual(state_res.archived_entries, 2)
            self.assertEqual(state_res.kept_entries, 1)
            self.assertEqual(cfg.state_file.read_text(encoding="utf-8"), f"# Active State\n\n{e3}\n")
            state_arch = (cfg.compact_archive_dir / "state-archive.md").read_text(encoding="utf-8")
            self.assertIn("continuation line 1", state_arch)
            self.assertIn("continuation line 2", state_arch)
            self.assertNotIn("Newest giant bullet", state_arch)

            dec_res = next(r for r in live.mind_results if r.file == "mind/decisions.md")
            self.assertTrue(dec_res.changed)
            self.assertEqual(dec_res.archived_entries, 2)
            self.assertEqual(dec_res.kept_entries, 1)
            self.assertLessEqual(dec_res.kept_chars, 120)
            dec_text = cfg.decisions_file.read_text(encoding="utf-8")
            self.assertIn("## 2026-12-01 Third", dec_text)
            self.assertNotIn("## 2026-10-01 First", dec_text)
            self.assertNotIn("## 2026-11-01 Second", dec_text)

            mem_res = next(r for r in live.mind_results if r.file == "mind/memory.md")
            self.assertFalse(mem_res.changed)
            self.assertEqual(mem_res.max_chars, 0)
            self.assertEqual(cfg.memory_file.read_text(encoding="utf-8"), big_mem)

            # Second run is 100% idempotent even though state.md still has 1 entry > state_max_chars!
            again = compact_vault(cfg, dry_run=False)
            state_again = next(r for r in again.mind_results if r.file == "mind/state.md")
            self.assertFalse(state_again.changed)
            self.assertEqual(state_again.archived_entries, 0)
            self.assertEqual(state_again.kept_entries, 1)
            self.assertEqual(state_again.kept_chars, state_again.current_chars)

            # Format report preserves legacy substrings and includes char metrics.
            formatted = format_compact_report(live)
            self.assertIn("total=3, archived=2, already_archived=0, kept=1", formatted)
            self.assertIn(f"chars={state_res.current_chars}->{state_res.kept_chars}", formatted)

    def test_handoff_char_cap_promotes_decisions_json_and_respects_privacy_and_tighter_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[compact]",
                        "handoff_max_entries = 10",
                        "handoff_max_chars = 240",
                        "state_max_entries = 2",
                        "state_max_chars = 10000",
                    ]
                )
                + "\n",
            )
            handoff_content = "\n".join(
                [
                    "# Session Handoff",
                    "",
                    "## 2026-12-08 09:00 · claude · sess1111",
                    "- **Decision (Compact):** Enforce per-file character caps safely.",
                    "- Summary details: " + ("x" * 100),
                    "",
                    "## 2026-12-08 10:00 · codex · sess2222",
                    "- **Decision (Compact):** Enforce per-file character caps safely.",
                    "- **Decision:** Never drop the newest active entry.",
                    "- Summary details: " + ("y" * 100),
                    "",
                    "## 2026-12-08 11:00 · plain · sess3333",
                    "- Current active handoff note.",
                    "",
                ]
            )
            _write(vault / "mind" / "handoff.md", handoff_content)
            # Combined limits: state_max_entries=2 is tighter than state_max_chars=10000 -> entry cap wins.
            _write(vault / "mind" / "state.md", "# State\n\n- S1\n- S2\n- S3\n")
            # Private memory file exceeding caps must stay untouched (fail-closed).
            priv_mem = "---\nvisibility: private\n---\n# Private Memory\n\n- P1\n- P2\n- P3\n"
            _write(vault / "mind" / "memory.md", priv_mem)

            # CLI --dry-run --json reports exact counts & promoted decisions with zero writes.
            out_dry = io.StringIO()
            with redirect_stdout(out_dry):
                rc_dry = cli_main(["compact", "--vault", str(vault), "--strict", "--dry-run", "--json"])
            self.assertEqual(rc_dry, 0)
            dry_json = json.loads(out_dry.getvalue())
            self.assertEqual(dry_json["total_promoted_decisions"], 2)
            handoff_dry = next(r for r in dry_json["mind_results"] if r["file"] == "mind/handoff.md")
            self.assertEqual(handoff_dry["archived_entries"], 2)
            self.assertEqual(handoff_dry["kept_entries"], 1)
            self.assertEqual(handoff_dry["promoted_decisions"], 2)
            self.assertLessEqual(handoff_dry["kept_chars"], 240)
            self.assertFalse((vault / "mind" / "decisions.md").exists())
            self.assertEqual((vault / "mind" / "handoff.md").read_text(encoding="utf-8"), handoff_content)

            # Live --json run archives oldest 2 handoff cards, promotes 2 deduplicated decisions,
            # applies tighter entry cap on state.md, and skips private memory.md.
            out_live = io.StringIO()
            with redirect_stdout(out_live):
                rc_live = cli_main(["compact", "--vault", str(vault), "--strict", "--json"])
            self.assertEqual(rc_live, 0)
            live_json = json.loads(out_live.getvalue())
            self.assertEqual(live_json["total_promoted_decisions"], 2)
            self.assertEqual(
                [r["file"] for r in live_json["mind_results"]],
                ["mind/handoff.md", "mind/state.md", "mind/decisions.md"],
            )
            dec_live = next(r for r in live_json["mind_results"] if r["file"] == "mind/decisions.md")
            self.assertFalse(dec_live["changed"])
            self.assertEqual(dec_live["archived_entries"], 0)
            state_live = next(r for r in live_json["mind_results"] if r["file"] == "mind/state.md")
            self.assertEqual(state_live["archived_entries"], 1)
            self.assertEqual(state_live["kept_entries"], 2)

            decisions_text = (vault / "mind" / "decisions.md").read_text(encoding="utf-8")
            self.assertEqual(decisions_text.count("Enforce per-file character caps safely."), 1)
            self.assertIn("Never drop the newest active entry.", decisions_text)
            self.assertEqual((vault / "mind" / "memory.md").read_text(encoding="utf-8"), priv_mem)

            # Idempotent repeat run produces 0 archived entries and 0 promoted decisions.
            cfg = load_config(vault, require_file=True)
            repeat = compact_vault(cfg, dry_run=False)
            self.assertEqual(repeat.total_archived_entries, 0)
            self.assertEqual(repeat.total_promoted_decisions, 0)

    def test_utf8_bom_handoff_without_preamble_compacts_and_promotes_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nhandoff_max_entries = 5\nhandoff_max_chars = 120\n",
            )
            cfg = load_config(vault, require_file=True)
            handoff_raw = (
                "## 2026-12-01 09:00 · claude · sess1111\n"
                "- **Decision:** Keep BOM safe.\n"
                "- Extra context payload to push total characters above cap.\n\n"
                "## 2026-12-02 10:00 · codex · sess2222\n"
                "- Latest active card.\n"
            )
            cfg.handoff_file.parent.mkdir(parents=True, exist_ok=True)
            cfg.handoff_file.write_bytes(b"\xef\xbb\xbf" + handoff_raw.encode("utf-8"))

            rep = compact_vault(cfg, dry_run=False)
            res = next(r for r in rep.mind_results if r.file == "mind/handoff.md")
            self.assertTrue(res.changed)
            self.assertEqual(res.total_entries, 2)
            self.assertEqual(res.archived_entries, 1)
            self.assertEqual(res.kept_entries, 1)
            self.assertEqual(res.promoted_decisions, 1)
            self.assertIn("Keep BOM safe.", cfg.decisions_file.read_text(encoding="utf-8"))
            self.assertIn("sess2222", cfg.handoff_file.read_text(encoding="utf-8"))
            self.assertNotIn("sess1111", cfg.handoff_file.read_text(encoding="utf-8"))

            again = compact_vault(cfg, dry_run=False)
            self.assertEqual(again.total_archived_entries, 0)
            self.assertEqual(again.total_promoted_decisions, 0)


if __name__ == "__main__":
    unittest.main()
