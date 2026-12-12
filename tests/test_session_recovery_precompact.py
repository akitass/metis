"""Unit tests for v0.8.0 orphan-session recovery notices and `PreCompact` hook support."""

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
from metis.adapters import get_adapter
from metis.adapters.claude import (
    CLAUDE_EXPECTED_EVENTS,
    build_claude_hooks_config,
    merge_claude_settings_config,
)
from metis.checkpoints import record_checkpoint
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.doctor import run_doctor
from metis.handoff import upsert_handoff_card
from metis.hooks import (
    build_session_context,
    handle_pre_compact,
    handle_pre_invocation,
    handle_session_start,
    handle_stop,
)
from metis.sessions import (
    MAX_LEDGER_SESSIONS,
    get_session_ledger_path,
    load_session_ledger,
    save_session_ledger,
)

SESSION_A = "aaaa1111-2222-3333-4444-555566667777"
SESSION_B = "bbbb1111-2222-3333-4444-555566667777"
SESSION_C = "cccc1111-2222-3333-4444-555566667777"
RECOVERY_A = (
    "- Recovery notice: Previous session aaaa1111 (claude) "
    "ended without a handoff card or checkpoint."
)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _context(output: dict) -> str:
    return output.get("hookSpecificOutput", {}).get("additionalContext", "")


class _VaultCase(unittest.TestCase):
    """Temp vault + out-of-vault state dir; sessions start well in the past so real file
    mtimes never fall inside a session's activity window unless a test sets them there."""

    config_toml = (
        "[vault]\nname = 'DemoOS'\nlanguage = 'en'\n"
        "[hooks]\nrequire_checkpoint_on_edit = false\n"
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.vault = root / "vault"
        self.state_dir = root / "state"
        _write(self.vault / CONFIG_FILENAME, self.config_toml)
        _write(self.vault / "mind" / "state.md", "# Active State\nShip v0.8.0.\n")
        _write(self.vault / "wiki" / "release.md", "# Release\nRelease notes for the engine.\n")
        self._env = mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(self.state_dir)})
        self._env.start()
        self.cfg = load_config(self.vault)
        self.t0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=6)

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _start(self, session_id: str, at: datetime, adapter: str = "claude") -> str:
        out = handle_session_start(
            {"session_id": session_id, "cwd": str(self.vault)},
            adapter=adapter,
            explicit_vault=self.vault,
            now=at,
        )
        return _context(out)

    def _turn(self, session_id: str, at: datetime, prompt: str = "release notes") -> None:
        handle_pre_invocation(
            {"session_id": session_id, "prompt": prompt, "cwd": str(self.vault)},
            adapter="claude",
            explicit_vault=self.vault,
            now=at,
        )


class TestOrphanSessionLedger(_VaultCase):
    def test_unclosed_session_yields_one_time_notice_then_notified(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        self._turn(SESSION_A, self.t0 + timedelta(minutes=2))

        ledger = load_session_ledger(self.cfg)
        entry = ledger[SESSION_A]
        self.assertEqual(entry["turns"], 2)
        self.assertEqual(entry["adapter"], "claude")
        self.assertFalse(entry["closed"])
        self.assertFalse(entry["notified"])
        for key in ("session_id", "started_at", "last_seen_at"):
            self.assertIn(key, entry)
        # The ledger lives strictly outside the vault.
        with self.assertRaises(ValueError):
            get_session_ledger_path(self.cfg).resolve().relative_to(self.vault.resolve())

        ctx_b = self._start(SESSION_B, self.t0 + timedelta(minutes=30))
        self.assertIn(RECOVERY_A, ctx_b)
        lines = ctx_b.splitlines()
        pending_idx = next(i for i, ln in enumerate(lines) if ln.startswith("- Pending queue:"))
        self.assertEqual(lines[pending_idx + 1], RECOVERY_A)
        self.assertTrue(load_session_ledger(self.cfg)[SESSION_A]["notified"])

        # Never repeats in later sessions.
        ctx_c = self._start(SESSION_C, self.t0 + timedelta(minutes=60))
        self.assertNotIn("Recovery notice", ctx_c)

    def test_recent_session_is_not_reported_before_idle_threshold(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        self._turn(SESSION_A, self.t0 + timedelta(minutes=2))
        ctx_b = self._start(SESSION_B, self.t0 + timedelta(minutes=5))
        self.assertNotIn("Recovery notice", ctx_b)
        self.assertFalse(load_session_ledger(self.cfg)[SESSION_A]["notified"])

    def test_live_transcript_suppresses_notice(self) -> None:
        transcript = _write(Path(self._tmp.name) / "transcripts" / "a.jsonl", "{}\n")
        handle_session_start(
            {"session_id": SESSION_A, "cwd": str(self.vault), "transcript_path": str(transcript)},
            adapter="claude",
            explicit_vault=self.vault,
            now=self.t0,
        )
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        self._turn(SESSION_A, self.t0 + timedelta(minutes=2))
        # Transcript was touched "just now" (real clock), so session A is still active.
        ctx_b = self._start(SESSION_B, datetime.now(timezone.utc))
        self.assertNotIn("Recovery notice", ctx_b)

    def test_stop_closes_session_and_new_turn_reopens_it(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        self._turn(SESSION_A, self.t0 + timedelta(minutes=2))
        handle_stop(
            {"session_id": SESSION_A, "cwd": str(self.vault)},
            adapter="claude",
            explicit_vault=self.vault,
            now=self.t0 + timedelta(minutes=3),
        )
        self.assertTrue(load_session_ledger(self.cfg)[SESSION_A]["closed"])
        self.assertNotIn("Recovery notice", self._start(SESSION_B, self.t0 + timedelta(minutes=40)))

        self._turn(SESSION_A, self.t0 + timedelta(minutes=41))
        self.assertFalse(load_session_ledger(self.cfg)[SESSION_A]["closed"])

    def test_matching_handoff_card_suppresses_notice_and_closes(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        self._turn(SESSION_A, self.t0 + timedelta(minutes=2))
        upsert_handoff_card(
            self.cfg,
            session_id=SESSION_A,
            label="Release prep",
            body="- **Summary:** Drafted release notes.",
            now=self.t0 + timedelta(minutes=2),
        )
        ctx_b = self._start(SESSION_B, self.t0 + timedelta(minutes=30))
        self.assertNotIn("Recovery notice", ctx_b)
        entry = load_session_ledger(self.cfg)[SESSION_A]
        self.assertTrue(entry["closed"])
        self.assertFalse(entry["notified"])

    def test_matching_checkpoint_suppresses_notice_and_closes(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        self._turn(SESSION_A, self.t0 + timedelta(minutes=2))
        record_checkpoint(
            self.cfg,
            summary="Drafted release notes.",
            harness="claude",
            session=SESSION_A,
            refs=["wiki/release.md"],
            now=self.t0 + timedelta(minutes=2),
        )
        ctx_b = self._start(SESSION_B, self.t0 + timedelta(minutes=30))
        self.assertNotIn("Recovery notice", ctx_b)
        self.assertTrue(load_session_ledger(self.cfg)[SESSION_A]["closed"])

    def test_single_turn_session_without_edits_is_reviewed_silently(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        ctx_b = self._start(SESSION_B, self.t0 + timedelta(minutes=30))
        self.assertNotIn("Recovery notice", ctx_b)
        entry = load_session_ledger(self.cfg)[SESSION_A]
        self.assertTrue(entry["reviewed"])
        self.assertFalse(entry["notified"])

    def test_single_turn_session_with_vault_edit_in_window_is_reported(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        edited = self.vault / "wiki" / "release.md"
        edit_ts = (self.t0 + timedelta(minutes=4)).timestamp()
        os.utime(edited, (edit_ts, edit_ts))
        ctx_b = self._start(SESSION_B, self.t0 + timedelta(minutes=30))
        self.assertIn(RECOVERY_A, ctx_b)
        self.assertTrue(load_session_ledger(self.cfg)[SESSION_A]["vault_edits"])

    def test_private_vault_edit_is_not_counted(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        secret = _write(self.vault / "private" / "diary.md", "# Diary\nPrivate.\n")
        edit_ts = (self.t0 + timedelta(minutes=4)).timestamp()
        os.utime(secret, (edit_ts, edit_ts))
        ctx_b = self._start(SESSION_B, self.t0 + timedelta(minutes=30))
        self.assertNotIn("Recovery notice", ctx_b)

    def test_resumed_current_session_is_never_reported(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        self._turn(SESSION_A, self.t0 + timedelta(minutes=2))
        ctx = self._start(SESSION_A, self.t0 + timedelta(minutes=45))
        self.assertNotIn("Recovery notice", ctx)
        self.assertFalse(load_session_ledger(self.cfg)[SESSION_A]["notified"])

    def test_multiple_orphans_report_newest_with_count_and_mark_all(self) -> None:
        self._start(SESSION_A, self.t0)
        self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        self._turn(SESSION_A, self.t0 + timedelta(minutes=2))
        self._start(SESSION_B, self.t0 + timedelta(minutes=3))
        self._turn(SESSION_B, self.t0 + timedelta(minutes=4))
        self._turn(SESSION_B, self.t0 + timedelta(minutes=5))
        ctx = self._start(SESSION_C, self.t0 + timedelta(minutes=40))
        self.assertIn("- Recovery notice: Previous session bbbb1111 (claude)", ctx)
        self.assertIn("(+1 more)", ctx)
        ledger = load_session_ledger(self.cfg)
        self.assertTrue(ledger[SESSION_A]["notified"])
        self.assertTrue(ledger[SESSION_B]["notified"])

    def test_ledger_is_capped_to_newest_sessions(self) -> None:
        sessions = {
            f"s{idx:03d}": {
                "session_id": f"s{idx:03d}",
                "adapter": "claude",
                "started_at": (self.t0 + timedelta(minutes=idx)).isoformat(),
                "last_seen_at": (self.t0 + timedelta(minutes=idx)).isoformat(),
                "turns": 1,
                "closed": True,
                "notified": False,
            }
            for idx in range(MAX_LEDGER_SESSIONS + 6)
        }
        self.assertTrue(save_session_ledger(self.cfg, sessions))
        kept = load_session_ledger(self.cfg)
        self.assertEqual(len(kept), MAX_LEDGER_SESSIONS)
        self.assertNotIn("s000", kept)
        self.assertIn(f"s{MAX_LEDGER_SESSIONS + 5:03d}", kept)

    def test_unwritable_runtime_dir_fails_open(self) -> None:
        with mock.patch("metis.sessions.atomic_write_text", side_effect=PermissionError("read-only")):
            ctx = self._start(SESSION_A, self.t0)
            self._turn(SESSION_A, self.t0 + timedelta(minutes=1))
        self.assertIn("# Metis Session Context", ctx)
        self.assertEqual(load_session_ledger(self.cfg), {})

    def test_corrupt_ledger_is_ignored(self) -> None:
        _write(get_session_ledger_path(self.cfg), "{not json")
        ctx = self._start(SESSION_A, self.t0)
        self.assertIn("# Metis Session Context", ctx)
        self.assertIn(SESSION_A, load_session_ledger(self.cfg))

    def test_notice_follows_health_warning_and_respects_budget(self) -> None:
        notice = RECOVERY_A
        with mock.patch("metis.hooks.detect_compact_overflows", return_value=("mind/state.md",)):
            ctx = build_session_context(self.cfg, max_tokens=400, now=self.t0, recovery_notice=notice)
        lines = ctx.splitlines()
        health_idx = next(i for i, ln in enumerate(lines) if ln.startswith("- Health warning:"))
        self.assertEqual(lines[health_idx + 1], notice)
        tiny = build_session_context(self.cfg, max_tokens=30, now=self.t0, recovery_notice=notice)
        from metis.search import estimate_tokens

        self.assertLessEqual(estimate_tokens(tiny), 30)


class TestPreCompactHook(_VaultCase):
    def _run_cli(self, payload: dict, adapter: str) -> str:
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
            rc = cli_main(["hook", "pre-compact", "--adapter", adapter, "--vault", str(self.vault)])
        self.assertEqual(rc, 0)
        return out.getvalue()

    def test_claude_emits_plain_text_reminder_for_compaction_summary(self) -> None:
        stdout = self._run_cli(
            {"session_id": SESSION_A, "trigger": "auto", "cwd": str(self.vault)}, "claude"
        )
        with self.assertRaises(json.JSONDecodeError):
            json.loads(stdout)
        self.assertIn("# Metis Pre-Compact Reminder", stdout)
        self.assertIn("(trigger: auto)", stdout)
        self.assertIn("`mind/handoff.md`", stdout)
        self.assertIn("· aaaa1111`", stdout)
        self.assertIn(f"metis checkpoint --session {SESSION_A} --harness claude", stdout)
        self.assertIn("off the record", stdout)
        self.assertIn("`mind/profile.md`", stdout)  # default protected file
        self.assertEqual(load_session_ledger(self.cfg)[SESSION_A]["compactions"], 1)

    def test_other_adapters_use_their_own_contracts(self) -> None:
        payload = {"session_id": SESSION_A, "trigger": "manual", "cwd": str(self.vault)}
        agy = json.loads(self._run_cli(payload, "antigravity"))
        self.assertIn("Pre-Compact Reminder", agy["injectSteps"][0]["systemMessage"]["systemMessage"])
        hermes = json.loads(self._run_cli(payload, "hermes"))
        self.assertEqual(hermes["event"], "pre-compact")
        self.assertIn("metis checkpoint", hermes["context"])
        codex = self._run_cli(payload, "codex")
        self.assertIn("# Metis Pre-Compact Reminder", codex)

    def test_payload_normalization(self) -> None:
        event = get_adapter("claude").parse_pre_compact(
            {
                "session_id": " abc ",
                "trigger": "AUTO",
                "custom_instructions": None,
                "cwd": "/tmp/x",
                "transcript_path": "/tmp/t.jsonl",
            }
        )
        self.assertEqual(event.session_id, "abc")
        self.assertEqual(event.trigger, "auto")
        self.assertEqual(event.custom_instructions, "")
        self.assertEqual(event.vault_candidates, ("/tmp/x",))
        self.assertEqual(event.transcript_path, "/tmp/t.jsonl")
        agy = get_adapter("antigravity").parse_pre_compact({"conversationId": "conv-1"})
        self.assertEqual(agy.session_id, "conv-1")
        empty = get_adapter("hermes").parse_pre_compact("not a dict")  # type: ignore[arg-type]
        self.assertEqual(empty.session_id, "")

    def test_off_the_record_compaction_emits_nothing(self) -> None:
        stdout = self._run_cli(
            {
                "session_id": SESSION_A,
                "trigger": "manual",
                "custom_instructions": "keep this off the record",
            },
            "claude",
        )
        self.assertEqual(stdout.strip(), "")

    def test_protected_handoff_routes_to_proposals(self) -> None:
        _write(
            self.vault / CONFIG_FILENAME,
            self.config_toml
            + "[proposals]\nprotected_files = ['mind/profile.md', 'mind/handoff.md']\n",
        )
        out = handle_pre_compact(
            {"session_id": SESSION_A}, adapter="claude", explicit_vault=self.vault
        )
        self.assertIsInstance(out, str)
        self.assertIn("metis proposals add --target handoff", out)
        self.assertNotIn("Update only this session's card", out)

    def test_no_vault_fails_open_with_empty_output(self) -> None:
        with tempfile.TemporaryDirectory() as other:
            with mock.patch("metis.hooks.Path.cwd", return_value=Path(other)):
                out = handle_pre_compact({"cwd": other}, adapter="claude")
                self.assertEqual(out, "")
                self.assertEqual(handle_pre_compact({"cwd": other}, adapter="hermes"), {})

    def test_bad_stdin_fails_open(self) -> None:
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("{broken")), redirect_stdout(out):
            rc = cli_main(["hook", "pre-compact", "--adapter", "claude", "--vault", str(self.vault)])
        self.assertEqual(rc, 0)
        self.assertIn("Pre-Compact Reminder", out.getvalue())


class TestClaudePreCompactConfigAndDoctor(_VaultCase):
    def test_config_includes_pre_compact_and_merge_is_idempotent(self) -> None:
        cfg = build_claude_hooks_config(python_cmd="python3")
        self.assertEqual(
            cfg["PreCompact"][0]["hooks"][0]["command"],
            "python3 -P -m metis hook pre-compact --adapter claude",
        )
        user_hook = {"matcher": "manual", "hooks": [{"type": "command", "command": "echo mine"}]}
        merged = merge_claude_settings_config(
            {"hooks": {"PreCompact": [user_hook]}}, python_cmd="python3"
        )
        merged_twice = merge_claude_settings_config(merged, python_cmd="python3")
        self.assertEqual(merged, merged_twice)
        self.assertEqual(len(merged_twice["hooks"]["PreCompact"]), 2)
        self.assertEqual(merged_twice["hooks"]["PreCompact"][0], user_hook)

    def _write_claude_settings(self, events: tuple[str, ...]) -> None:
        full = build_claude_hooks_config(python_cmd="python3")
        settings = {"hooks": {ev: full[ev] for ev in events}}
        _write(self.vault / ".claude" / "settings.json", json.dumps(settings))

    def test_doctor_accepts_pre_v080_claude_hooks_with_upgrade_hint(self) -> None:
        self._write_claude_settings(CLAUDE_EXPECTED_EVENTS)
        report = run_doctor(load_config(self.vault), probe_python=False)
        claude = report.hooks["claude"]
        self.assertTrue(claude.installed)
        self.assertFalse(claude.has_issues)
        self.assertEqual(claude.missing_events, ())
        self.assertEqual(claude.details["missing_optional_events"], ["PreCompact"])
        self.assertTrue(any("PreCompact" in w for w in report.warnings))

    def test_doctor_reports_pre_compact_when_installed(self) -> None:
        self._write_claude_settings((*CLAUDE_EXPECTED_EVENTS, "PreCompact"))
        report = run_doctor(load_config(self.vault), probe_python=False)
        claude = report.hooks["claude"]
        self.assertFalse(claude.has_issues)
        self.assertIn("PreCompact", claude.present_events)
        self.assertEqual(claude.details["missing_optional_events"], [])
        self.assertFalse(any("PreCompact" in w for w in report.warnings))


if __name__ == "__main__":
    unittest.main()
