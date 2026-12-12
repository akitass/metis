"""Tests for multi-device conflict-free stream sharding (#30)."""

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
from metis.checkpoints import (
    build_brief,
    get_latest_public_checkpoint,
    iter_public_checkpoints,
    list_checkpoint_sessions,
    load_checkpoint_records,
    record_checkpoint,
)
from metis.config import (
    CONFIG_FILENAME,
    DEVICE_ID_ENV_VAR,
    STATE_DIR_ENV_VAR,
    get_device_slug,
    load_config,
    render_default_config_toml,
)
from metis.distill import collect_review_packet, mark_distilled, record_prepared_packet
from metis.doctor import run_doctor
from metis.hooks import _has_fresh_checkpoint
from metis.learn import add_learning, dismiss_learning, list_learnings
from metis.verify import run_verify

T0 = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
SHARD_CONFIG = "[vault]\nname = 'ShardOS'\n[hooks]\nshard_stream_by_device = true\n"


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class _ShardBase(unittest.TestCase):
    config_text = SHARD_CONFIG

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.vault = self.tmp / "vault"
        _write(self.vault / CONFIG_FILENAME, self.config_text)
        self._env = mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(self.tmp / "state")})
        self._env.start()
        self.cfg = load_config(self.vault, require_file=True)
        self.stream = self.cfg.stream_dir

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class TestShardConfig(unittest.TestCase):
    def test_flag_defaults_false_and_parses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "v"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'X'\n")
            cfg = load_config(vault)
            self.assertFalse(cfg.hooks.shard_stream_by_device)
            self.assertEqual(cfg.checkpoints_write_file(), cfg.checkpoints_file)
            self.assertEqual(cfg.learnings_write_file(), cfg.learnings_file)
            self.assertFalse(cfg.to_dict()["hooks"]["shard_stream_by_device"])

            _write(vault / CONFIG_FILENAME, SHARD_CONFIG)
            cfg = load_config(vault)
            self.assertTrue(cfg.hooks.shard_stream_by_device)
            self.assertEqual(cfg.checkpoints_write_file("Mac-1").name, "checkpoints.mac-1.jsonl")
            self.assertEqual(cfg.learnings_write_file("srv").name, "learnings.srv.jsonl")

        self.assertIn("shard_stream_by_device = false", render_default_config_toml())

    def test_device_slug_from_env_is_sanitized(self) -> None:
        with mock.patch.dict(os.environ, {DEVICE_ID_ENV_VAR: "Home Server #2"}):
            self.assertEqual(get_device_slug(), "home-server-2")

    def test_ledger_discovery_ignores_foreign_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "v"
            cfg = load_config(vault)
            for name in (
                "checkpoints.jsonl", "checkpoints.mac.jsonl", "checkpoints.srv.jsonl",
                "checkpoints.bad name.jsonl", "checkpoints..jsonl", "checkpoints.mac.jsonl.bak",
                "learnings.mac.jsonl",
            ):
                _write(cfg.stream_dir / name, "")
            names = [p.name for p in cfg.checkpoint_ledger_files]
            self.assertEqual(names, ["checkpoints.jsonl", "checkpoints.mac.jsonl", "checkpoints.srv.jsonl"])
            self.assertEqual([p.name for p in cfg.learning_ledger_files], ["learnings.mac.jsonl"])


class TestShardedCheckpoints(_ShardBase):
    def test_writes_to_device_shard_and_daily_log(self) -> None:
        res = record_checkpoint(self.cfg, summary="Mac work", session="s-mac", now=T0, device_slug="mac")
        self.assertEqual(res.checkpoints_file, "stream/checkpoints.mac.jsonl")
        self.assertEqual(res.daily_log_file, "stream/2026-12-11.mac.md")
        self.assertFalse(self.cfg.checkpoints_file.exists())
        self.assertFalse((self.stream / "2026-12-11.md").exists())

        with mock.patch.dict(os.environ, {DEVICE_ID_ENV_VAR: "Home-Server"}):
            res2 = record_checkpoint(self.cfg, summary="Server work", session="s-srv", now=T0 + timedelta(minutes=5))
        self.assertEqual(res2.checkpoints_file, "stream/checkpoints.home-server.jsonl")
        self.assertEqual(len(_jsonl(self.stream / "checkpoints.mac.jsonl")), 1)
        self.assertEqual(len(_jsonl(self.stream / "checkpoints.home-server.jsonl")), 1)

    def test_cross_file_dedup_chronological_merge_and_idempotency(self) -> None:
        base_rec = {
            "event_id": "chk-shared", "timestamp": (T0 + timedelta(hours=1)).isoformat(),
            "harness": "manual", "session": "s1", "summary": "Shared event (base copy)",
        }
        _write(self.cfg.checkpoints_file, json.dumps(base_rec) + "\n")
        record_checkpoint(self.cfg, summary="Newest on server", event_id="chk-new", session="s3",
                          now=T0 + timedelta(hours=3), device_slug="srv")
        record_checkpoint(self.cfg, summary="Oldest on mac", event_id="chk-old", session="s2",
                          now=T0, device_slug="mac")
        # Same event_id synced into another shard: must be merged away.
        dup = dict(base_rec, summary="Shared event (shard copy)")
        with (self.stream / "checkpoints.mac.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dup) + "\n")

        merged = load_checkpoint_records(self.cfg)
        self.assertEqual([r.event_id for r in merged], ["chk-old", "chk-shared", "chk-new"])
        self.assertEqual(merged[1].summary, "Shared event (base copy)")

        latest = get_latest_public_checkpoint(self.cfg)
        self.assertEqual(latest.event_id, "chk-new")
        self.assertEqual([r.event_id for r in iter_public_checkpoints(self.cfg)], ["chk-new", "chk-shared", "chk-old"])
        self.assertEqual(list_checkpoint_sessions(self.cfg), {"s1", "s2", "s3"})

        brief = build_brief(self.cfg, days=7, now=T0 + timedelta(hours=4))
        self.assertTrue(brief.checkpoints_file_exists)
        self.assertEqual([r.event_id for r in brief.checkpoints], ["chk-new", "chk-shared", "chk-old"])

        # Idempotent by event_id across ledgers: an event stored on another device is not re-written.
        again = record_checkpoint(self.cfg, summary="Retry", event_id="chk-new", now=T0, device_slug="mac")
        self.assertTrue(again.duplicate)
        self.assertEqual(len(_jsonl(self.stream / "checkpoints.mac.jsonl")), 2)

    def test_stop_gate_sees_checkpoints_in_other_shards(self) -> None:
        self.assertFalse(_has_fresh_checkpoint(self.cfg, clean_session="sess-123456789", required_since=T0))
        record_checkpoint(self.cfg, summary="Done", session="sess-123456789", now=T0 + timedelta(minutes=1),
                          device_slug="srv")
        self.assertTrue(_has_fresh_checkpoint(self.cfg, clean_session="sess-123456789", required_since=T0))

    def test_privacy_and_redaction_apply_to_shards(self) -> None:
        _write(self.vault / "private" / "diary.md", "# Diary\n")
        res = record_checkpoint(
            self.cfg, summary="Rotated api_key=sk-SECRETSECRETSECRET1234 today", refs=["wiki/a.md", "private/diary.md"],
            now=T0, device_slug="mac",
        )
        stored = _jsonl(self.stream / "checkpoints.mac.jsonl")[0]
        self.assertNotIn("SECRETSECRET", json.dumps(stored))
        self.assertNotIn("private/diary.md", stored["refs"])
        self.assertEqual(stored["private_refs_count"], 1)
        self.assertEqual(res.record.refs, ("wiki/a.md",))

        # A foreign shard with a private-only record is filtered by readers.
        foreign = {
            "event_id": "chk-priv", "timestamp": (T0 + timedelta(hours=1)).isoformat(), "harness": "manual",
            "session": "x", "summary": "Notes in private/diary.md", "refs": ["private/diary.md"],
        }
        _write(self.stream / "checkpoints.srv.jsonl", json.dumps(foreign) + "\n")
        public_ids = [r.event_id for r in iter_public_checkpoints(self.cfg)]
        self.assertNotIn("chk-priv", public_ids)
        self.assertEqual(get_latest_public_checkpoint(self.cfg).event_id, res.record.event_id)

    def test_unsharded_mode_keeps_single_file_but_still_reads_shards(self) -> None:
        _write(self.vault / CONFIG_FILENAME, "[vault]\nname = 'Single'\n")
        cfg = load_config(self.vault, require_file=True)
        _write(
            self.stream / "checkpoints.srv.jsonl",
            json.dumps({"event_id": "chk-srv", "timestamp": T0.isoformat(), "harness": "hermes",
                        "session": "srv", "summary": "Server checkpoint"}) + "\n",
        )
        res = record_checkpoint(cfg, summary="Local", now=T0 + timedelta(minutes=1), device_slug="mac")
        self.assertEqual(res.checkpoints_file, "stream/checkpoints.jsonl")
        self.assertEqual(res.daily_log_file, "stream/2026-12-11.md")
        self.assertEqual([r.event_id for r in load_checkpoint_records(cfg)], ["chk-srv", res.record.event_id])


class TestShardedLearnings(_ShardBase):
    def test_add_list_merge_and_cross_shard_dismiss(self) -> None:
        a = add_learning(self.cfg, candidate="Mac learning", scope="metis", now=T0 + timedelta(minutes=2),
                         device_slug="mac")
        b = add_learning(self.cfg, candidate="Server learning", now=T0, device_slug="srv")
        self.assertEqual(a.learnings_file, "stream/learnings.mac.jsonl")
        self.assertEqual(b.learnings_file, "stream/learnings.srv.jsonl")
        self.assertFalse(self.cfg.learnings_file.exists())

        listed = list_learnings(self.cfg)
        self.assertEqual([r.id for r in listed], [b.record.id, a.record.id])

        mac_before = (self.stream / "learnings.mac.jsonl").read_text(encoding="utf-8")
        res = dismiss_learning(self.cfg, a.record.id, reason="done", now=T0 + timedelta(hours=1),
                               device_slug="srv")
        self.assertFalse(res.already_dismissed)
        self.assertEqual(res.learnings_file, "stream/learnings.srv.jsonl")
        # The other device's shard is never rewritten: a tombstone goes to this device's shard.
        self.assertEqual((self.stream / "learnings.mac.jsonl").read_text(encoding="utf-8"), mac_before)
        srv_rows = _jsonl(self.stream / "learnings.srv.jsonl")
        self.assertEqual([(r["id"], r["status"]) for r in srv_rows],
                         [(b.record.id, "active"), (a.record.id, "dismissed")])

        self.assertEqual([r.id for r in list_learnings(self.cfg)], [b.record.id])
        all_rows = {r.id: r for r in list_learnings(self.cfg, include_dismissed=True)}
        self.assertEqual(all_rows[a.record.id].status, "dismissed")
        self.assertEqual(all_rows[a.record.id].dismissed_reason, "done")
        self.assertEqual(all_rows[a.record.id].candidate, "Mac learning")

        again = dismiss_learning(self.cfg, a.record.id, device_slug="mac")
        self.assertTrue(again.already_dismissed)
        with self.assertRaises(FileNotFoundError):
            dismiss_learning(self.cfg, "lrn-missing", device_slug="mac")

    def test_own_shard_dismiss_updates_in_place_and_ids_unique_across_shards(self) -> None:
        a = add_learning(self.cfg, candidate="Same text", now=T0, device_slug="mac")
        b = add_learning(self.cfg, candidate="Same text", now=T0, device_slug="srv")
        self.assertNotEqual(a.record.id, b.record.id)
        dismiss_learning(self.cfg, a.record.id, device_slug="mac", now=T0 + timedelta(hours=1))
        rows = _jsonl(self.stream / "learnings.mac.jsonl")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "dismissed")

    def test_secret_and_private_redaction_in_shards(self) -> None:
        _write(self.vault / "private" / "health.md", "# Health\n")
        res = add_learning(
            self.cfg, candidate="token=abcdef1234567890XYZ works", source="private/health.md",
            now=T0, device_slug="mac",
        )
        raw = (self.stream / "learnings.mac.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("abcdef1234567890XYZ", raw)
        self.assertNotIn("private/health.md", raw)
        self.assertEqual(res.record.source, "")

    def test_cli_learn_list_reads_shards(self) -> None:
        add_learning(self.cfg, candidate="Server-side learning", now=T0, device_slug="srv")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_main(["learn", "list", "--vault", str(self.vault), "--json"]), 0)
        self.assertIn("Server-side learning", out.getvalue())


class TestShardCompatibility(_ShardBase):
    def test_verify_doctor_and_distill_with_shards_only(self) -> None:
        _write(
            self.vault / "mind" / "rules.md",
            "# Rules\n- Record checkpoints in `stream/checkpoints.jsonl` and learnings in `stream/learnings.jsonl`.\n",
        )
        record_checkpoint(self.cfg, summary="Mac checkpoint", now=T0, device_slug="mac")
        add_learning(self.cfg, candidate="Shard learning", now=T0, device_slug="srv")

        report = run_verify(self.cfg, now=T0)
        self.assertEqual(report.broken_references, ())

        doctor = run_doctor(self.cfg, now=T0, probe_python=False)
        ledgers = doctor.config.stream_ledgers
        self.assertTrue(ledgers["shard_stream_by_device"])
        self.assertEqual(ledgers["checkpoints"], ["stream/checkpoints.mac.jsonl"])
        self.assertEqual(ledgers["learnings"], ["stream/learnings.srv.jsonl"])
        self.assertFalse(any("ledger" in e.lower() for e in doctor.errors))

        packet = collect_review_packet(self.cfg)
        self.assertIn("Mac checkpoint", json.dumps(packet.checkpoints))
        self.assertIn("Shard learning", json.dumps(packet.learnings))

    def test_distill_review_surfaces_late_synced_shard_checkpoints(self) -> None:
        record_checkpoint(self.cfg, summary="Laptop checkpoint", event_id="chk-laptop", now=T0, device_slug="mac")
        record_prepared_packet(self.cfg, collect_review_packet(self.cfg))
        mark_distilled(self.cfg, now=T0 + timedelta(minutes=20))
        self.assertEqual(collect_review_packet(self.cfg).checkpoints, ())
        # The server recorded this at T0+10m while offline; its shard arrives after the cursor moved.
        late = {
            "event_id": "chk-server-late", "timestamp": (T0 + timedelta(minutes=10)).isoformat(),
            "harness": "hermes", "session": "srv", "summary": "Server checkpoint synced late",
        }
        _write(self.stream / "checkpoints.srv.jsonl", json.dumps(late) + "\n")
        ids = [c["event_id"] for c in collect_review_packet(self.cfg).checkpoints]
        self.assertEqual(ids, ["chk-server-late"])

    def test_doctor_warns_when_device_id_unset(self) -> None:
        with mock.patch.dict(os.environ, {DEVICE_ID_ENV_VAR: ""}):
            doctor = run_doctor(self.cfg, now=T0, probe_python=False)
        self.assertTrue(any(DEVICE_ID_ENV_VAR in w for w in doctor.warnings))
        with mock.patch.dict(os.environ, {DEVICE_ID_ENV_VAR: "laptop"}):
            doctor = run_doctor(self.cfg, now=T0, probe_python=False)
        self.assertFalse(any(DEVICE_ID_ENV_VAR in w for w in doctor.warnings))
        self.assertEqual(doctor.config.stream_ledgers["device"], "laptop")

    def test_doctor_warns_on_malformed_shard_lines(self) -> None:
        _write(self.stream / "checkpoints.srv.jsonl", "{broken\n")
        doctor = run_doctor(self.cfg, now=T0, probe_python=False)
        self.assertTrue(any("checkpoints.srv.jsonl" in w and "malformed" in w for w in doctor.warnings))
        self.assertEqual(load_checkpoint_records(self.cfg), [])


if __name__ == "__main__":
    unittest.main()
