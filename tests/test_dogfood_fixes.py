"""Regression tests for the v0.10.2 dogfooding fixes (#33, #34, #35, #36)."""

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
from metis.adapters import NormalizedStopEvent, normalize_windows_command_path
from metis.adapters.claude import build_claude_hooks_config
from metis.checkpoints import record_checkpoint
from metis.compact import compact_vault
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.distill import (
    collect_distill_bundle,
    collect_review_packet,
    get_distill_state_path,
    mark_distilled,
    record_prepared_packet,
)
from metis.doctor import run_doctor
from metis.handoff import upsert_handoff_card
from metis.hooks import record_stop_event
from metis.localtime import format_local_time, resolve_timezone, to_local
from metis.upgrade import upgrade_vault

REPO_ROOT = Path(__file__).resolve().parent.parent
WIN_PY = r"C:\Users\Jane\Python313\python.exe"
POSIX_PY = "C:/Users/Jane/Python313/python.exe"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _claude_settings(python: str) -> dict:
    """Settings as written before v0.10.2 (no path normalization)."""
    events = {
        "SessionStart": "session-start",
        "UserPromptSubmit": "pre-invocation",
        "PreCompact": "pre-compact",
        "Stop": "stop",
    }
    return {
        "hooks": {
            event: [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": f"{python} -m metis hook {name} --adapter claude"}
                    ],
                }
            ]
            for event, name in events.items()
        }
    }


def _commands(settings: dict) -> list[str]:
    return [h["command"] for entries in settings["hooks"].values() for e in entries for h in e["hooks"]]


class _VaultTestCase(unittest.TestCase):
    config = "[vault]\nname = 'Demo'\n"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name) / "vault"
        _write(self.vault / CONFIG_FILENAME, self.config)
        env = mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(Path(tmp.name) / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.cfg = load_config(self.vault, require_file=True)

    def _cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_main([*args, "--vault", str(self.vault)])
        return code, out.getvalue(), err.getvalue()


class TestClaudeHookPaths(_VaultTestCase):
    """#33: Claude Code runs hooks in Git Bash, which strips unquoted backslashes."""

    def setUp(self) -> None:
        super().setUp()
        self.settings = self.vault / ".claude" / "settings.json"

    def _hook_errors(self) -> list[str]:
        report = run_doctor(self.cfg, probe_python=False)
        return [err for err in report.errors if "backslash" in err]

    def test_normalizer_rewrites_windows_paths_only(self) -> None:
        self.assertEqual(normalize_windows_command_path(WIN_PY), POSIX_PY)
        self.assertEqual(
            normalize_windows_command_path(r'"C:\Program Files\Py\python.exe" -u'),
            '"C:/Program Files/Py/python.exe" -u',
        )
        self.assertEqual(normalize_windows_command_path(r"\\srv\share\python.exe"), "//srv/share/python.exe")
        self.assertEqual(normalize_windows_command_path("py -3"), "py -3")
        with mock.patch("metis.adapters.sys.platform", "linux"):
            # An escaped space is a legitimate POSIX path, not a Windows separator.
            self.assertEqual(
                normalize_windows_command_path(r"/home/jane/My\ Env/bin/python"),
                r"/home/jane/My\ Env/bin/python",
            )
        with mock.patch("metis.adapters.sys.platform", "win32"):
            self.assertEqual(
                normalize_windows_command_path(r".venv\Scripts\python.exe"), ".venv/Scripts/python.exe"
            )

    def test_builder_normalizes_python_and_path_arguments(self) -> None:
        config = build_claude_hooks_config(python_cmd=WIN_PY, extra_args=r'--vault "C:\My Vault"')
        commands = _commands({"hooks": config})
        self.assertEqual(len(commands), 4)
        for command in commands:
            self.assertTrue(command.startswith(f"{POSIX_PY} -P -m metis hook "), command)
            self.assertTrue(command.endswith('--adapter claude --vault "C:/My Vault"'), command)

    def test_setup_writes_forward_slashes(self) -> None:
        code, _, _ = self._cli("setup", "--adapter", "claude", "--python", WIN_PY, "--no-index")
        self.assertEqual(code, 0)
        commands = _commands(json.loads(self.settings.read_text(encoding="utf-8")))
        self.assertEqual(len(commands), 4)
        self.assertFalse([c for c in commands if "\\" in c])

    def test_doctor_flags_backslashes_and_upgrade_heals(self) -> None:
        settings = _claude_settings(WIN_PY)
        user_hook = {"matcher": "Bash", "hooks": [{"type": "command", "command": r"echo C:\keep\me"}]}
        settings["hooks"]["Stop"].append(user_hook)
        _write(self.settings, json.dumps(settings))

        errors = self._hook_errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("settings.json", errors[0])
        self.assertIn("metis upgrade", errors[0])
        code, out, _ = self._cli("doctor", "--strict")
        self.assertNotEqual(code, 0)
        self.assertIn("backslash", out)

        dry = upgrade_vault(self.vault, dry_run=True, probe_python=False)
        self.assertIsNotNone(dry.hooks[0].files[".claude/settings.json"])
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), settings)

        upgrade_vault(self.vault, probe_python=False)
        healed = json.loads(self.settings.read_text(encoding="utf-8"))
        metis_commands = [c for c in _commands(healed) if "metis hook" in c]
        self.assertEqual(len(metis_commands), 4)
        for command in metis_commands:
            self.assertTrue(command.startswith(f"{POSIX_PY} -P -m metis hook "), command)
        # The user's own hook is neither rewritten nor reported.
        self.assertIn(user_hook, healed["hooks"]["Stop"])
        self.assertEqual(self._hook_errors(), [])

    def test_doctor_checks_settings_local_without_settings_json(self) -> None:
        local = _write(
            self.vault / ".claude" / "settings.local.json", json.dumps(_claude_settings(WIN_PY))
        )
        errors = self._hook_errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("settings.local.json", errors[0])
        self.assertTrue(run_doctor(self.cfg, probe_python=False).has_issues)
        _write(local, json.dumps(_claude_settings(POSIX_PY)))
        self.assertEqual(self._hook_errors(), [])


class TestLocalStreamDates(_VaultTestCase):
    """#34: daily Markdown files follow the local date; JSONL stays in UTC."""

    LATE = datetime(2026, 12, 11, 21, 45, tzinfo=timezone.utc)  # 00:45 on 12-12 in UTC+3

    def _in_zone(self, hours: int):
        zone = timezone(timedelta(hours=hours))
        patcher = mock.patch("metis.localtime.resolve_timezone", return_value=zone)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_checkpoint_after_local_midnight_lands_in_the_local_day(self) -> None:
        self._in_zone(3)
        res = record_checkpoint(self.cfg, summary="Night work", event_id="evt-night", now=self.LATE)
        self.assertEqual(res.daily_log_file, "stream/2026-12-12.md")
        self.assertFalse((self.vault / "stream" / "2026-12-11.md").exists())
        text = (self.vault / "stream" / "2026-12-12.md").read_text(encoding="utf-8")
        self.assertIn("# Daily Outcomes — 2026-12-12", text)
        self.assertIn("## 00:45 UTC+03:00 · evt-night", text)
        ledger = (self.vault / "stream" / "checkpoints.jsonl").read_text(encoding="utf-8")
        self.assertEqual(json.loads(ledger)["timestamp"], "2026-12-11T21:45:00+00:00")

        again = record_checkpoint(self.cfg, summary="Night work", event_id="evt-night", now=self.LATE)
        self.assertTrue(again.duplicate)
        self.assertEqual(again.daily_log_file, "stream/2026-12-12.md")

    def test_zone_behind_utc_uses_the_previous_day(self) -> None:
        self._in_zone(-5)
        moment = datetime(2026, 12, 12, 2, 0, tzinfo=timezone.utc)
        res = record_checkpoint(self.cfg, summary="Evening work", now=moment)
        self.assertEqual(res.daily_log_file, "stream/2026-12-11.md")

    def test_duplicate_still_finds_pre_upgrade_utc_day_file(self) -> None:
        with mock.patch("metis.localtime.resolve_timezone", return_value=timezone.utc):
            record_checkpoint(self.cfg, summary="Old entry", event_id="evt-old", now=self.LATE)
        self._in_zone(3)
        res = record_checkpoint(self.cfg, summary="Old entry", event_id="evt-old", now=self.LATE)
        self.assertTrue(res.duplicate)
        self.assertEqual(res.daily_log_file, "stream/2026-12-11.md")

    def test_sharded_log_and_stop_trace_use_the_local_day(self) -> None:
        self._in_zone(3)
        _write(self.vault / CONFIG_FILENAME, self.config + "[hooks]\nshard_stream_by_device = true\n")
        cfg = load_config(self.vault)
        res = record_checkpoint(cfg, summary="Sharded", now=self.LATE, device_slug="mac")
        self.assertEqual(res.daily_log_file, "stream/2026-12-12.mac.md")
        trace = record_stop_event(
            cfg, NormalizedStopEvent(session_id="s1", summary="Done"),
            adapter_label="claude", now=self.LATE, device_slug="mac",
        )
        self.assertEqual(trace.name, "2026-12-12-mac.md")
        self.assertIn("[00:45:00 | claude", trace.read_text(encoding="utf-8"))

    def test_compact_measures_stream_age_in_local_days(self) -> None:
        self._in_zone(-5)
        # 20:00 on 12-14 locally, already 12-15 in UTC: the file is exactly 14 local days old.
        _write(self.vault / "stream" / "2026-11-30.md", "# Boundary\n- keep\n")
        report = compact_vault(self.cfg, now=datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc))
        self.assertEqual(report.moved_files, ())

    def test_timezone_config_resolution_and_fallback(self) -> None:
        self.assertIsNone(resolve_timezone(self.cfg))
        self.assertEqual(to_local(self.cfg, self.LATE).utcoffset(), self.LATE.astimezone().utcoffset())

        def _cfg(name: str):
            _write(self.vault / CONFIG_FILENAME, f"[vault]\nname = 'Demo'\ntimezone = '{name}'\n")
            return load_config(self.vault)

        self.assertIs(resolve_timezone(_cfg("UTC")), timezone.utc)
        for bad in ("Not/AZone", "../etc/passwd", "Europe"):
            self.assertIsNone(resolve_timezone(_cfg(bad)), bad)
        zone = timezone(timedelta(hours=3))
        with mock.patch("metis.localtime.ZoneInfo", return_value=zone) as zone_info:
            self.assertIs(resolve_timezone(_cfg("Europe/Istanbul")), zone)
            zone_info.assert_called_once_with("Europe/Istanbul")
        _write(self.vault / CONFIG_FILENAME, "[vault]\ntimezone = 3\n")
        with self.assertRaises(ValueError):
            load_config(self.vault)

    def test_offset_label(self) -> None:
        for minutes, label in ((0, "UTC"), (180, "UTC+03:00"), (-210, "UTC-03:30")):
            moment = datetime(2026, 1, 1, 9, 5, tzinfo=timezone(timedelta(minutes=minutes)))
            self.assertEqual(format_local_time(moment), f"09:05 {label}")


class TestDistillMarkDone(_VaultTestCase):
    """#35: `mark-done` marks exactly the sources of the last prepared packet."""

    def setUp(self) -> None:
        super().setUp()
        _write(self.vault / "01-inbox" / "draft.md", "# Draft\nUntouched inbox idea.\n")
        _write(self.vault / "stream" / "2026-12-09-dev.md", "# Stream\n- Did a thing.\n")

    def _state(self) -> dict:
        return json.loads(get_distill_state_path(self.cfg).read_text(encoding="utf-8"))

    def _pending(self) -> list[str]:
        return [item.path for item in collect_distill_bundle(self.cfg).items]

    def test_review_mark_done_leaves_inbox_and_new_files_pending(self) -> None:
        record_checkpoint(self.cfg, summary="Before prepare", event_id="evt-1", now=NOW)
        upsert_handoff_card(self.cfg, session_id="aaaa1111", label="One", body="- First.", now=NOW)
        code, _, err = self._cli("distill", "prepare", "--review")
        self.assertEqual((code, err), (0, ""))
        manifest = self._state()["prepared_packet"]
        self.assertEqual(manifest["mode"], "review")
        self.assertIn("stream/2026-12-09-dev.md", manifest["sources"])
        self.assertNotIn("01-inbox/draft.md", manifest["sources"])

        # Everything below appears after `prepare`.
        _write(self.vault / "stream" / "2026-12-08-new.md", "# Stream\n- Later file.\n")
        record_checkpoint(self.cfg, summary="After prepare", event_id="evt-2", now=NOW + timedelta(days=3))
        upsert_handoff_card(self.cfg, session_id="bbbb2222", label="Two", body="- Second.", now=NOW)

        code, out, _ = self._cli("distill", "mark-done", "--no-index", "--json")
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertTrue(result["marked"])
        self.assertNotIn("01-inbox/draft.md", result["marked_files"])

        pending = self._pending()
        self.assertIn("01-inbox/draft.md", pending)
        self.assertIn("stream/2026-12-08-new.md", pending)
        self.assertNotIn("stream/2026-12-09-dev.md", pending)
        packet = collect_review_packet(self.cfg)
        self.assertEqual([c["event_id"] for c in packet.checkpoints], ["evt-2"])
        self.assertEqual([c["session_id"] for c in packet.handoff_cards], ["bbbb2222"])

    def test_default_prepare_marks_inbox_but_not_later_edits(self) -> None:
        self._cli("distill", "prepare")
        stream = self.vault / "stream" / "2026-12-09-dev.md"
        _write(stream, stream.read_text(encoding="utf-8") + "- Added later.\n")
        code, out, _ = self._cli("distill", "mark-done", "--no-index")
        self.assertEqual(code, 0)
        self.assertIn("2 inbox/stream file(s)", out)
        self.assertIn("still pending: stream/2026-12-09-dev.md", out)
        self.assertEqual(self._pending(), ["stream/2026-12-09-dev.md"])

    def test_default_packet_does_not_swallow_checkpoints_or_cards(self) -> None:
        record_checkpoint(self.cfg, summary="Not in a default packet", event_id="evt-1", now=NOW)
        upsert_handoff_card(self.cfg, session_id="aaaa1111", label="One", body="- First.", now=NOW)
        record_prepared_packet(self.cfg, collect_distill_bundle(self.cfg))
        mark_distilled(self.cfg, now=NOW + timedelta(days=1))
        packet = collect_review_packet(self.cfg)
        self.assertEqual([c["event_id"] for c in packet.checkpoints], ["evt-1"])
        self.assertEqual(len(packet.handoff_cards), 1)

    def test_items_omitted_for_budget_stay_pending(self) -> None:
        for idx in range(6):
            _write(self.vault / "01-inbox" / f"n{idx}.md", "# Note\n" + "many words here " * 80)
        bundle = collect_distill_bundle(self.cfg, max_tokens=600)
        self.assertTrue(bundle.truncated)
        before = set(self._pending())
        record_prepared_packet(self.cfg, bundle)
        result = mark_distilled(self.cfg)
        self.assertEqual(set(self._pending()), before - {item.path for item in bundle.items})
        self.assertEqual(result["truncated_sources"], [i.path for i in bundle.items if i.truncated])

    def test_mark_done_without_prepared_packet_marks_nothing(self) -> None:
        code, out, _ = self._cli("distill", "mark-done", "--no-index")
        self.assertEqual(code, 0)
        self.assertIn("No prepared distill packet", out)
        self.assertFalse(get_distill_state_path(self.cfg).exists())

        self._cli("distill", "prepare", "--review")
        self._cli("distill", "mark-done", "--no-index")
        state = self._state()
        self.assertIsNone(state["prepared_packet"])
        # A second call has no batch left and must not move the cursor.
        _, out, _ = self._cli("distill", "mark-done", "--no-index", "--json")
        self.assertFalse(json.loads(out)["marked"])
        self.assertEqual(self._state(), state)
        self.assertEqual(self._pending(), ["01-inbox/draft.md"])

    def test_legacy_time_cursor_is_converted_before_it_moves(self) -> None:
        record_checkpoint(self.cfg, summary="Old", event_id="evt-old", now=NOW - timedelta(days=2))
        record_checkpoint(self.cfg, summary="New", event_id="evt-new", now=NOW)
        legacy = {"last_distilled_at": (NOW - timedelta(days=1)).isoformat(), "processed_hashes": {}}
        _write(get_distill_state_path(self.cfg), json.dumps(legacy))
        record_prepared_packet(self.cfg, collect_distill_bundle(self.cfg))
        mark_distilled(self.cfg, now=NOW + timedelta(days=1))
        self.assertEqual(
            [c["event_id"] for c in collect_review_packet(self.cfg).checkpoints], ["evt-new"]
        )

    def test_source_made_private_after_prepare_is_not_tracked(self) -> None:
        draft = self.vault / "01-inbox" / "draft.md"
        record_prepared_packet(self.cfg, collect_distill_bundle(self.cfg))
        _write(draft, "---\nvisibility: private\n---\n# Draft\n")
        mark_distilled(self.cfg)
        self.assertNotIn("01-inbox/draft.md", self._state()["processed_hashes"])

    def test_prepare_survives_unwritable_state_dir(self) -> None:
        with mock.patch("metis.__main__.record_prepared_packet", side_effect=PermissionError("denied")):
            code, out, err = self._cli("distill", "prepare")
        self.assertEqual(code, 0)
        self.assertIn("# Metis Distill Packet", out)
        self.assertIn("could not record the prepared packet", err)


class TestInstallProtocol(unittest.TestCase):
    """#36: onboarding questions come only after `metis doctor --strict`."""

    def test_onboarding_is_deferred_until_after_doctor_strict(self) -> None:
        text = (REPO_ROOT / "INSTALL.md").read_text(encoding="utf-8")
        rules = text[text.index("## Ground rules") : text.index("## Step 1")]
        self.assertIn("Install first, interview last.", rules)
        self.assertIn("metis doctor --strict", rules)
        self.assertIn("AGENTS.md", rules)

        new_vault = text.index("## Step 3C")
        verify = text.index("## Step 4")
        onboarding = text.index("## Step 5")
        checklist = text.index("## Step 6")
        self.assertIn("Do not ask for names, focus, or style yet", text[new_vault:verify])
        self.assertIn('metis doctor --vault "<vault>" --strict', text[verify:onboarding])
        self.assertIn("only after `metis doctor --strict` passes", text[onboarding:checklist])
        # The questions themselves appear once, inside the onboarding step.
        self.assertEqual(text.count("How should I address you"), 1)
        self.assertIn("How should I address you", text[onboarding:checklist])
        final = text[checklist:]
        self.assertLess(final.index("--strict"), final.index("onboarding questions asked"))


if __name__ == "__main__":
    unittest.main()
