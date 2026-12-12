"""Unit tests for `metis distill prepare --review` (memory maintenance & contradiction review)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.checkpoints import record_checkpoint
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.distill import (
    REVIEW_SECTION_ACTIVITY,
    REVIEW_SECTION_BASELINE,
    REVIEW_SECTION_SYNTHESIS,
    collect_distill_bundle,
    collect_review_packet,
    mark_distilled,
    record_prepared_packet,
    render_review_packet,
)
from metis.handoff import upsert_handoff_card
from metis.learn import add_learning, dismiss_learning
from metis.search import estimate_tokens


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class TestDistillReview(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.vault = root / "vault"
        _write(self.vault / CONFIG_FILENAME, "[vault]\nname = 'DemoOS'\nlanguage = 'en'\n")
        _write(self.vault / "mind" / "memory.md", "# Memory\n- Prefers Python stdlib only.\n")
        _write(self.vault / "mind" / "rules.md", "# User Rules\n- Keep replies short.\n")
        _write(self.vault / "mind" / "state.md", "# Active State\n- Shipping v0.8.0 this week.\n")
        _write(self.vault / "mind" / "decisions.md", "# Decisions\n- Ledger lives outside the vault.\n")
        _write(self.vault / "stream" / "2026-12-10-dev.md", "# Stream\n## Morning\n- Refactored hooks.\n")
        self._env = mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(root / "state")})
        self._env.start()
        self.cfg = load_config(self.vault)
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _seed_activity(self) -> str:
        upsert_handoff_card(
            self.cfg,
            session_id="sess1234abcd",
            label="Release prep",
            body="- **Summary:** Drafted the changelog.\n- **Decision:** Ship on Friday.",
            now=self.now,
        )
        record_checkpoint(
            self.cfg,
            summary="Changelog drafted for the release.",
            harness="claude",
            session="sess1234abcd",
            refs=["mind/state.md"],
            now=self.now,
        )
        return add_learning(self.cfg, candidate="User prefers Friday releases.", scope="metis", now=self.now).record.id

    def test_packet_has_three_sections_and_all_sources(self) -> None:
        learning_id = self._seed_activity()
        packet = collect_review_packet(self.cfg)
        self.assertTrue(packet.has_work)
        self.assertEqual([c["session_id"] for c in packet.handoff_cards], ["sess1234"])
        self.assertEqual(len(packet.checkpoints), 1)
        # Newest-first: the checkpoint's daily outcomes log plus the device stream log.
        self.assertEqual(
            [s["path"] for s in packet.stream_logs],
            ["stream/2026-12-10.md", "stream/2026-12-10-dev.md"],
        )
        self.assertEqual([lrn["id"] for lrn in packet.learnings], [learning_id])
        self.assertEqual(
            {b["key"] for b in packet.baseline}, {"memory", "rules", "state", "decisions"}
        )

        text = render_review_packet(packet, self.cfg)
        activity = text.index(f"## {REVIEW_SECTION_ACTIVITY}")
        baseline = text.index(f"## {REVIEW_SECTION_BASELINE}")
        synthesis = text.index(f"## {REVIEW_SECTION_SYNTHESIS}")
        self.assertLess(activity, baseline)
        self.assertLess(baseline, synthesis)
        self.assertIn("User prefers Friday releases.", text)
        self.assertIn("Ship on Friday.", text)
        self.assertIn("Prefers Python stdlib only.", text)
        # Embedded note headings never collide with packet sections.
        self.assertNotIn("\n## Morning", text)
        self.assertIn("\n###### Morning", text)

        steps = "\n".join(packet.synthesis_instructions)
        self.assertIn("metis note edit mind/memory.md --expected-sha256", steps)
        self.assertIn("metis proposals add --target", steps)
        self.assertIn("`mind/profile.md`", steps)
        self.assertIn("contradiction", steps.lower())
        self.assertIn("metis learn dismiss <id>", steps)
        self.assertIn(learning_id, steps)
        self.assertIn("metis distill mark-done", steps)
        self.assertIn("explicit approval", steps)

    def test_cursor_skips_processed_sources_but_keeps_active_learnings(self) -> None:
        learning_id = self._seed_activity()
        record_prepared_packet(self.cfg, collect_review_packet(self.cfg))
        mark_distilled(self.cfg, now=self.now + timedelta(minutes=5))
        packet = collect_review_packet(self.cfg)
        self.assertEqual(packet.handoff_cards, ())
        self.assertEqual(packet.checkpoints, ())
        self.assertEqual(packet.stream_logs, ())
        self.assertEqual([lrn["id"] for lrn in packet.learnings], [learning_id])

        # A new checkpoint and an updated handoff card after the cursor show up again.
        record_checkpoint(
            self.cfg,
            summary="Tagged the release.",
            harness="claude",
            session="sess1234abcd",
            refs=["mind/state.md"],
            now=self.now + timedelta(hours=1),
        )
        upsert_handoff_card(
            self.cfg,
            session_id="sess1234abcd",
            label="Release prep",
            body="- **Summary:** Tagged and shipped.",
            now=self.now + timedelta(hours=1),
        )
        packet2 = collect_review_packet(self.cfg)
        self.assertEqual([c["summary"] for c in packet2.checkpoints], ["Tagged the release."])
        self.assertEqual(len(packet2.handoff_cards), 1)
        self.assertIn("Tagged and shipped.", packet2.handoff_cards[0]["content"])

        # Dismissed learnings disappear; --all re-includes processed sources.
        dismiss_learning(self.cfg, learning_id, reason="Merged into memory.")
        self.assertEqual(collect_review_packet(self.cfg).learnings, ())
        self.assertEqual(len(collect_review_packet(self.cfg, include_all=True).checkpoints), 2)

    def test_privacy_guard_excludes_private_notes_and_off_record_material(self) -> None:
        _write(
            self.vault / "mind" / "memory.md",
            "---\nvisibility: private\n---\n# Memory\nSECRET-MEMORY-CONTENT\n",
        )
        _write(self.vault / "private" / "diary.md", "# Diary\nSECRET-DIARY\n")
        _write(
            self.vault / "stream" / "2026-12-10-secret.md",
            "---\nvisibility: private\n---\n# Stream\nSECRET-STREAM\n",
        )
        _write(self.vault / "stream" / "2026-12-10-otr.md", "# Stream\nThis is off the record: SECRET-OTR\n")
        upsert_handoff_card(
            self.cfg,
            session_id="otr00000",
            label="Hidden",
            body="- Keep this off the record: SECRET-CARD",
            now=self.now,
        )
        packet = collect_review_packet(self.cfg)
        blob = json.dumps(packet.to_dict()) + render_review_packet(packet, self.cfg)
        for marker in ("SECRET-MEMORY-CONTENT", "SECRET-DIARY", "SECRET-STREAM", "SECRET-OTR", "SECRET-CARD"):
            self.assertNotIn(marker, blob)
        self.assertNotIn("memory", {b["key"] for b in packet.baseline})
        self.assertNotIn("mind/memory.md", packet.baseline_empty)

    def test_secrets_are_redacted_from_handoff_cards(self) -> None:
        token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        upsert_handoff_card(
            self.cfg,
            session_id="tok00000",
            label="Token",
            body=f"- Rotated credential {token}",
            now=self.now,
        )
        packet = collect_review_packet(self.cfg)
        self.assertNotIn(token, json.dumps(packet.to_dict()))

    def test_token_budget_is_respected_and_overflow_counted(self) -> None:
        for idx in range(12):
            _write(
                self.vault / "stream" / f"2026-11-{idx + 1:02d}-dev.md",
                "# Stream\n" + ("- Long activity line with many words. " * 60) + "\n",
            )
        for idx in range(10):
            add_learning(self.cfg, candidate=f"Learning number {idx} about the release process.", now=self.now)
        budget = 1500
        packet = collect_review_packet(self.cfg, max_tokens=budget)
        self.assertTrue(packet.truncated)
        self.assertLessEqual(packet.tokens_used, budget)
        self.assertGreater(packet.omitted["stream_logs"], 0)
        self.assertGreater(len(packet.learnings), 0)
        self.assertGreater(len(packet.baseline), 0)
        rendered = render_review_packet(packet, self.cfg)
        self.assertLessEqual(estimate_tokens(rendered), int(budget * 1.15))
        self.assertIn("more omitted for budget", rendered)
        with self.assertRaises(ValueError):
            collect_review_packet(self.cfg, max_tokens=0)

    def test_empty_memory_template_is_flagged_and_protected_memory_routes_to_proposals(self) -> None:
        _write(self.vault / "mind" / "memory.md", "# Memory\n\n<!-- Distilled facts. -->\n")
        packet = collect_review_packet(self.cfg)
        self.assertIn("mind/memory.md", packet.baseline_empty)
        self.assertIn("Empty (template only or missing): `mind/memory.md`", render_review_packet(packet, self.cfg))

        _write(
            self.vault / CONFIG_FILENAME,
            "[vault]\nname = 'DemoOS'\nlanguage = 'en'\n"
            "[proposals]\nprotected_files = ['mind/profile.md', 'mind/memory.md']\n",
        )
        cfg = load_config(self.vault)
        steps = "\n".join(collect_review_packet(cfg).synthesis_instructions)
        self.assertIn("metis proposals add --target memory", steps)
        self.assertNotIn("metis note edit", steps)

    def test_cli_review_json_and_default_mode_is_unchanged(self) -> None:
        self._seed_activity()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main(["distill", "prepare", "--review", "--json", "--vault", str(self.vault)])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["mode"], "review")
        self.assertEqual(data["activity"]["title"], REVIEW_SECTION_ACTIVITY)
        self.assertEqual(data["baseline"]["title"], REVIEW_SECTION_BASELINE)
        self.assertEqual(data["synthesis_instructions"]["title"], REVIEW_SECTION_SYNTHESIS)
        for key in ("handoff_cards", "checkpoints", "stream_logs", "learnings", "omitted"):
            self.assertIn(key, data["activity"])
        self.assertTrue(data["synthesis_instructions"]["steps"])

        out_text = io.StringIO()
        with redirect_stdout(out_text):
            cli_main(["distill", "--review", "--vault", str(self.vault)])
        self.assertIn("# Metis Memory Review Packet", out_text.getvalue())

        # Default packet (no --review) keeps its pre-v0.8.0 contract.
        out_default = io.StringIO()
        with redirect_stdout(out_default):
            cli_main(["distill", "prepare", "--json", "--vault", str(self.vault)])
        default = json.loads(out_default.getvalue())
        self.assertNotIn("mode", default)
        self.assertEqual(
            set(default),
            set(collect_distill_bundle(self.cfg).to_dict()),
        )

    def test_mark_done_records_handoff_cursor_and_reads_legacy_state(self) -> None:
        self._seed_activity()
        record_prepared_packet(self.cfg, collect_review_packet(self.cfg))
        state_path = mark_distilled(self.cfg, now=self.now)["state_path"]
        state = json.loads(Path(state_path).read_text(encoding="utf-8"))
        self.assertEqual(len(state["processed_handoff_cards"]), 1)
        # Legacy pre-v0.8.0 cursor (no handoff key): cards count as unprocessed.
        legacy = {"last_distilled_at": state["last_distilled_at"], "processed_hashes": state["processed_hashes"]}
        Path(state_path).write_text(json.dumps(legacy), encoding="utf-8")
        packet = collect_review_packet(self.cfg)
        self.assertEqual(len(packet.handoff_cards), 1)
        self.assertEqual(packet.checkpoints, ())


if __name__ == "__main__":
    unittest.main()
