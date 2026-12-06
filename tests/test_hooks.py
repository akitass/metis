"""Unit tests for cross-platform lifecycle hooks and agent adapter configs."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, load_config
from metis.hooks import (
    ANTIGRAVITY_HOOK_KEY,
    build_session_context,
    handle_session_start,
    handle_stop,
    install_hooks,
    record_stop_trace,
)
from metis.search import estimate_tokens


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class TestHooks(unittest.TestCase):
    def test_session_start_injects_mind_and_respects_privacy_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[vault]\nname = 'DemoOS'\nlanguage = 'tr'\n[assistant]\nname = 'Atlas'\n",
            )
            _write(vault / "mind" / "profile.md", "# Profile\nPrefers concise replies.\n")
            _write(vault / "mind" / "memory.md", "# Memory\nUses Python stdlib.\n")
            _write(
                vault / "mind" / "state.md",
                "---\nvisibility: private\n---\n# Secret State\nMUST_NOT_LEAK\n",
            )
            _write(vault / "mind" / "proposals.md", "- [ ] Review decision X\n- [x] Done\n")
            _write(vault / "01-inbox" / "item.md", "# New idea\n")
            _write(
                vault / "01-inbox" / "secret.md",
                "---\nvisibility: private\n---\n# Hidden\n",
            )

            cfg = load_config(vault, require_file=True)
            fixed_now = datetime(2026, 12, 6, 20, 40, tzinfo=timezone.utc)
            ctx = build_session_context(cfg, max_tokens=500, now=fixed_now)

            self.assertIn("DemoOS", ctx)
            self.assertIn("Current time: 2026-12-06 20:40 UTC", ctx)
            self.assertIn("Atlas", ctx)
            self.assertIn("1 inbox note(s), 1 proposal(s)", ctx)
            self.assertIn("Prefers concise replies.", ctx)
            self.assertIn("Uses Python stdlib.", ctx)
            self.assertNotIn("MUST_NOT_LEAK", ctx)
            self.assertLessEqual(estimate_tokens(ctx), 520)

    def test_session_start_adapter_contracts_and_payload_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            sub = vault / "02-projects" / "app"
            sub.mkdir(parents=True)
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'OS'\n")
            _write(vault / "mind" / "memory.md", "Remember architecture invariant.\n")

            # Antigravity contract (discovers vault from workspacePaths / cwd).
            agy_out = handle_session_start(
                {"cwd": str(sub), "workspacePaths": [str(vault)]},
                adapter="antigravity",
            )
            steps = agy_out["injectSteps"]
            self.assertEqual(len(steps), 1)
            msg = steps[0]["systemMessage"]["systemMessage"]
            self.assertIn("Remember architecture invariant.", msg)
            # Empty assistant_name should omit the Assistant header line cleanly.
            self.assertNotIn("- Assistant:", msg)

            # Claude Code contract.
            claude_out = handle_session_start(
                {"cwd": str(sub), "hook_event_name": "SessionStart"},
                adapter="claude",
            )
            specific = claude_out["hookSpecificOutput"]
            self.assertEqual(specific["hookEventName"], "SessionStart")
            self.assertIn("Remember architecture invariant.", specific["additionalContext"])

    def test_stop_hook_records_per_device_append_only_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[paths]\nstream = 'logs'\n")
            cfg = load_config(vault, require_file=True)

            fixed_time = datetime(2026, 12, 6, 20, 30, 15, tzinfo=timezone.utc)
            p1 = record_stop_trace(
                cfg,
                {
                    "conversationId": "abcdef12-3456-7890",
                    "terminationReason": "NO_TOOL_CALL",
                    "lastUserInput": "Build cross-platform\nhooks cleanly",
                },
                adapter="antigravity",
                now=fixed_time,
                device_slug="macbook",
            )
            p2 = record_stop_trace(
                cfg,
                {
                    "session_id": "99887766-1111",
                    "last_assistant_message": "Synced nightly digest.",
                },
                adapter="claude",
                now=fixed_time,
                device_slug="linux-vps",
            )

            self.assertEqual(p1, (vault / "logs" / "2026-12-06-macbook.md").resolve())
            self.assertEqual(p2, (vault / "logs" / "2026-12-06-linux-vps.md").resolve())
            self.assertNotEqual(p1, p2)

            text1 = p1.read_text(encoding="utf-8")
            self.assertIn("# Stream — 2026-12-06 (macbook)", text1)
            self.assertIn("antigravity | abcdef12 | NO_TOOL_CALL", text1)
            self.assertIn("Build cross-platform hooks cleanly", text1)

            # Continuation loops and empty payloads must be skipped cleanly.
            self.assertIsNone(
                record_stop_trace(
                    cfg,
                    {"continuationActive": True, "lastUserInput": "loop"},
                    adapter="antigravity",
                    now=fixed_time,
                )
            )
            self.assertIsNone(
                record_stop_trace(
                    cfg,
                    {"stop_hook_active": True, "last_assistant_message": "loop"},
                    adapter="claude",
                    now=fixed_time,
                )
            )
            self.assertIsNone(record_stop_trace(cfg, {}, adapter="antigravity", now=fixed_time))

            # handle_stop always returns {} (non-blocking).
            self.assertEqual(
                handle_stop({"cwd": str(vault), "lastUserInput": "done"}, adapter="antigravity"),
                {},
            )

    def test_install_hooks_is_non_destructive_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()

            # Pre-existing user configs must be preserved.
            _write(
                vault / ".agents" / "hooks.json",
                json.dumps({"my-custom-hook": {"Stop": [{"command": "echo hi"}]}}),
            )
            _write(
                vault / ".claude" / "settings.json",
                json.dumps(
                    {
                        "permissions": {"allow": ["Read"]},
                        "hooks": {
                            "Stop": [
                                {
                                    "matcher": "",
                                    "hooks": [{"type": "command", "command": "echo user-stop"}],
                                }
                            ]
                        },
                    }
                ),
            )

            # Install twice to prove idempotency.
            install_hooks(vault, adapters=("antigravity", "claude"), python_cmd="python3")
            install_hooks(vault, adapters=("antigravity", "claude"), python_cmd="python3")

            agy = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("my-custom-hook", agy)
            self.assertIn(ANTIGRAVITY_HOOK_KEY, agy)
            self.assertEqual(len(agy[ANTIGRAVITY_HOOK_KEY]["SessionStart"]), 1)
            self.assertIn("python3 -m metis hook session-start", agy[ANTIGRAVITY_HOOK_KEY]["SessionStart"][0]["command"])

            claude = json.loads((vault / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(claude["permissions"], {"allow": ["Read"]})
            # 1 preserved user Stop hook + exactly 1 Metis Stop hook (no duplicates!).
            self.assertEqual(len(claude["hooks"]["Stop"]), 2)
            self.assertEqual(len(claude["hooks"]["SessionStart"]), 1)

    def test_cli_hook_commands_and_fail_open_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'CliVault'\n")
            _write(vault / "mind" / "profile.md", "Profile loaded via CLI.\n")

            stdin_payload = json.dumps({"cwd": str(vault), "lastUserInput": "Hello hook"})
            out1 = io.StringIO()
            with mock.patch("sys.stdin", io.StringIO(stdin_payload)), redirect_stdout(out1):
                rc1 = cli_main(["hook", "session-start", "--adapter", "antigravity"])
            self.assertEqual(rc1, 0)
            data1 = json.loads(out1.getvalue())
            self.assertIn(
                "Profile loaded via CLI.",
                data1["injectSteps"][0]["systemMessage"]["systemMessage"],
            )

            # Broken config.toml -> hook fails open with {} and exit code 0!
            _write(vault / CONFIG_FILENAME, "[broken toml")
            out2 = io.StringIO()
            err2 = io.StringIO()
            with (
                mock.patch("sys.stdin", io.StringIO(stdin_payload)),
                redirect_stdout(out2),
                redirect_stderr(err2),
            ):
                rc2 = cli_main(["hook", "session-start", "--adapter", "claude", "--vault", str(vault)])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(out2.getvalue()), {})
            self.assertIn("warning", err2.getvalue().lower())


if __name__ == "__main__":
    unittest.main()
