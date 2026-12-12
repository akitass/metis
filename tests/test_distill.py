"""Unit tests for the on-demand `distill` / `compile` engine."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.distill import (
    append_proposal,
    collect_distill_bundle,
    get_distill_state_path,
    is_protected_distill_target,
    mark_distilled,
    record_prepared_packet,
    render_distill_prompt,
)
from metis.lint import run_lint


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class TestDistill(unittest.TestCase):
    def test_collects_public_inbox_and_stream_and_tracks_out_of_vault_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / "01-inbox" / "idea.md", "# Idea\nBuild local search.\n")
            _write(
                vault / "01-inbox" / "secret-idea.md",
                "---\nvisibility: private\n---\n# Secret\nDo not distill.\n",
            )
            stream_file = _write(
                vault / "stream" / "2026-12-06-dev.md",
                "# Stream\n- `[10:00:00]` Worked on config loader.\n",
            )
            _write(vault / "private" / "diary.md", "# Private\nNever read.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault)
                b1 = collect_distill_bundle(cfg)
                self.assertTrue(b1.has_work)
                self.assertEqual(b1.inbox_count, 1)
                self.assertEqual(b1.stream_count, 1)
                self.assertEqual(
                    [item.path for item in b1.items],
                    ["01-inbox/idea.md", "stream/2026-12-06-dev.md"],
                )

                # Mark distilled -> state file lives strictly outside vault.
                record_prepared_packet(cfg, b1)
                res = mark_distilled(cfg)
                self.assertEqual(res["tracked_files"], 2)
                state_path = get_distill_state_path(cfg)
                self.assertTrue(state_path.is_file())
                with self.assertRaises(ValueError):
                    state_path.resolve().relative_to(vault.resolve())

                # No changes -> 0 work, 2 unchanged skipped.
                b2 = collect_distill_bundle(cfg)
                self.assertFalse(b2.has_work)
                self.assertEqual(b2.skipped_unchanged, 2)

                # Append new line to stream -> detected automatically!
                _write(
                    stream_file,
                    stream_file.read_text(encoding="utf-8")
                    + "- `[18:00:00]` Added lint module.\n",
                )
                b3 = collect_distill_bundle(cfg)
                self.assertEqual([item.path for item in b3.items], ["stream/2026-12-06-dev.md"])
                self.assertEqual(b3.skipped_unchanged, 1)

                # include_all overrides cursor.
                b4 = collect_distill_bundle(cfg, include_all=True)
                self.assertEqual(len(b4.items), 2)

    def test_write_boundary_protects_profile_and_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[paths]\nmind = 'core'\n[mind_files]\nprofile = 'me.md'\ndecisions = 'adr.md'\n",
            )
            cfg = load_config(vault, require_file=True)

            self.assertTrue(is_protected_distill_target(cfg, "core/me.md"))
            self.assertTrue(is_protected_distill_target(cfg, cfg.decisions_file))
            self.assertFalse(is_protected_distill_target(cfg, "core/memory.md"))
            self.assertFalse(is_protected_distill_target(cfg, "core/state.md"))
            self.assertFalse(is_protected_distill_target(cfg, "wiki/topic.md"))

    def test_append_proposal_integrates_with_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            fixed = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
            cfg = load_config(vault)

            p1 = append_proposal(
                cfg,
                target="profile",
                summary="Prefers concise Turkish explanations",
                rationale="Observed repeatedly across sessions",
                source="stream/2026-12-06-dev.md",
                now=fixed,
            )
            append_proposal(
                cfg,
                target="decisions",
                summary="Use SQLite FTS5 outside vault for search",
                now=fixed,
            )

            self.assertEqual(p1, cfg.proposals_file)
            text = p1.read_text(encoding="utf-8")
            self.assertIn("`[profile]` Prefers concise Turkish explanations", text)
            self.assertIn("`[decisions]` Use SQLite FTS5 outside vault for search", text)

            # 0-token lint immediately sees both pending proposals!
            lint_report = run_lint(cfg)
            self.assertEqual(lint_report.proposals_count, 2)

            with self.assertRaises(ValueError):
                append_proposal(cfg, target="memory", summary="Invalid target")
            with self.assertRaises(ValueError):
                append_proposal(cfg, target="profile", summary="   ")

    def test_prompt_uses_config_paths_and_respects_token_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[vault]",
                        'name = "CustomOS"',
                        'language = "tr"',
                        "[paths]",
                        'inbox = "drop"',
                        'wiki = "kb"',
                        'archive = "old"',
                        'mind = "brain"',
                    ]
                ),
            )
            _write(vault / "drop" / "big.md", "token " * 300)

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                bundle = collect_distill_bundle(cfg, max_tokens=50)
                self.assertTrue(bundle.truncated)
                self.assertLessEqual(bundle.tokens_used, 50)

                prompt = render_distill_prompt(bundle, cfg)
                self.assertIn("`kb/`", prompt)
                self.assertIn("`old/`", prompt)
                self.assertIn("`brain/profile.md`", prompt)
                self.assertIn("`brain/decisions.md`", prompt)
                self.assertIn("`brain/proposals.md`", prompt)
                self.assertIn("(`tr`)", prompt)

    def test_cli_distill_compile_mark_done_and_propose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / "01-inbox" / "note.md", "# Note\nImportant insight.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                out1 = io.StringIO()
                with redirect_stdout(out1):
                    rc1 = cli_main(["compile", "--vault", str(vault), "--json"])
                self.assertEqual(rc1, 0)
                d1 = json.loads(out1.getvalue())
                self.assertTrue(d1["has_work"])
                self.assertEqual(d1["inbox_count"], 1)

                out2 = io.StringIO()
                with redirect_stdout(out2):
                    rc2 = cli_main(
                        [
                            "distill",
                            "propose",
                            "--vault",
                            str(vault),
                            "--target",
                            "decisions",
                            "--summary",
                            "Keep Git optional for end users",
                            "--json",
                        ]
                    )
                self.assertEqual(rc2, 0)
                d2 = json.loads(out2.getvalue())
                self.assertEqual(d2["target"], "decisions")

                out3 = io.StringIO()
                with redirect_stdout(out3):
                    rc3 = cli_main(["distill", "mark-done", "--vault", str(vault), "--json"])
                self.assertEqual(rc3, 0)
                d3 = json.loads(out3.getvalue())
                self.assertEqual(d3["tracked_files"], 1)
                self.assertIn("index_stats", d3)

    def test_custom_protected_files_distill_propose_and_approve_roundtrip(self) -> None:
        from metis.proposals import approve_proposal, list_proposals

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[proposals]",
                        'protected_files = ["mind/profile.md", "mind/decisions.md", "mind/memory.md", "wiki/charter.md"]',
                    ]
                )
                + "\n",
            )
            cfg = load_config(vault, require_file=True)

            self.assertTrue(is_protected_distill_target(cfg, "mind/memory.md"))
            self.assertTrue(is_protected_distill_target(cfg, "wiki/charter.md"))
            self.assertFalse(is_protected_distill_target(cfg, "mind/state.md"))

            # Distill prompt excludes protected mind/memory.md from direct allowed writes and lists it in write boundary.
            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                bundle = collect_distill_bundle(cfg)
            prompt = render_distill_prompt(bundle, cfg)
            self.assertIn("`mind/memory.md`", prompt)
            self.assertIn("`wiki/charter.md`", prompt)
            self.assertNotIn("concise `mind/memory.md`", prompt)

            # Queue proposals via CLI for both shorthand (`memory`) and relative path (`wiki/charter.md`).
            out1 = io.StringIO()
            with redirect_stdout(out1):
                rc1 = cli_main(
                    [
                        "distill",
                        "propose",
                        "--vault",
                        str(vault),
                        "--target",
                        "memory",
                        "--summary",
                        "Prefers local-first workflows",
                        "--json",
                    ]
                )
            self.assertEqual(rc1, 0)

            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = cli_main(
                    [
                        "distill",
                        "propose",
                        "--vault",
                        str(vault),
                        "--target",
                        "wiki/charter.md",
                        "--summary",
                        "Never add external API dependencies",
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0)

            # Unprotected target still fails cleanly.
            with self.assertRaises(ValueError):
                append_proposal(cfg, target="state", summary="Not protected")

            pending = list_proposals(cfg, status="pending")
            self.assertEqual(len(pending), 2)
            approve_proposal(cfg, "1")
            approve_proposal(cfg, "1")

            self.assertIn("Prefers local-first workflows", cfg.memory_file.read_text(encoding="utf-8"))
            self.assertIn(
                "Never add external API dependencies",
                (vault / "wiki" / "charter.md").read_text(encoding="utf-8"),
            )

            # A protected file with `visibility: private` frontmatter is rejected fail-closed.
            _write(
                vault / "wiki" / "charter.md",
                "---\nvisibility: private\n---\n# Secret Charter\n",
            )
            with self.assertRaises(ValueError):
                append_proposal(cfg, target="wiki/charter.md", summary="Should fail closed")


if __name__ == "__main__":
    unittest.main()
