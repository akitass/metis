"""Unit tests for cross-platform lifecycle hooks and agent adapter configs."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import _configure_hook_stdio, main as cli_main
from metis.adapters import (
    HOOK_ADAPTERS,
    INSTALLABLE_ADAPTERS,
    AntigravityAdapter,
    ClaudeAdapter,
    HermesAdapter,
    default_python_command,
    format_python_command_for_shell,
    get_adapter,
)
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.hooks import (
    ANTIGRAVITY_HOOK_KEY,
    build_pre_invocation_context,
    build_session_context,
    format_pre_invocation_output,
    handle_pre_invocation,
    handle_session_start,
    handle_stop,
    install_hooks,
    record_stop_trace,
    setup_vault_hooks,
)
from metis.search import estimate_tokens, index_vault, search_vault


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

            # Pre-existing user configs must be preserved (including on PreInvocation / UserPromptSubmit).
            _write(
                vault / ".agents" / "hooks.json",
                json.dumps(
                    {
                        "my-custom-hook": {"Stop": [{"command": "echo hi"}]},
                        ANTIGRAVITY_HOOK_KEY: {
                            "PreInvocation": [
                                {"type": "command", "command": "echo user-pre", "timeout": 5}
                            ],
                            "SessionStart": [
                                {
                                    "type": "command",
                                    "command": "python -m metis hook session-start --adapter antigravity",
                                    "timeout": 10,
                                }
                            ],
                        },
                    }
                ),
            )
            _write(
                vault / ".claude" / "settings.json",
                json.dumps(
                    {
                        "permissions": {"allow": ["Read"]},
                        "hooks": {
                            "UserPromptSubmit": [
                                {
                                    "matcher": "",
                                    "hooks": [{"type": "command", "command": "echo user-prompt"}],
                                }
                            ],
                            "Stop": [
                                {
                                    "matcher": "",
                                    "hooks": [{"type": "command", "command": "echo user-stop"}],
                                }
                            ],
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
            agy_group = agy[ANTIGRAVITY_HOOK_KEY]
            self.assertEqual(len(agy_group["SessionStart"]), 1)
            self.assertIn("python3 -P -m metis hook session-start --adapter antigravity", agy_group["SessionStart"][0]["command"])
            self.assertEqual(agy_group["SessionStart"][0]["timeout"], 10)
            # 1 preserved user PreInvocation hook + 1 Metis PreInvocation hook (no duplicates!).
            self.assertEqual(len(agy_group["PreInvocation"]), 2)
            self.assertEqual(agy_group["PreInvocation"][0]["command"], "echo user-pre")
            self.assertEqual(
                agy_group["PreInvocation"][1],
                {
                    "type": "command",
                    "command": "python3 -P -m metis hook pre-invocation --adapter antigravity",
                    "timeout": 10,
                },
            )
            self.assertEqual(len(agy_group["Stop"]), 1)
            self.assertEqual(
                agy_group["Stop"][0]["command"],
                "python3 -P -m metis hook stop --adapter antigravity",
            )

            claude = json.loads((vault / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(claude["permissions"], {"allow": ["Read"]})
            # Preserved user hooks + exactly 1 Metis hook per event (no duplicates!).
            self.assertEqual(len(claude["hooks"]["SessionStart"]), 1)
            self.assertEqual(len(claude["hooks"]["UserPromptSubmit"]), 2)
            self.assertEqual(
                claude["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"],
                "echo user-prompt",
            )
            self.assertEqual(
                claude["hooks"]["UserPromptSubmit"][1],
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python3 -P -m metis hook pre-invocation --adapter claude",
                        }
                    ],
                },
            )
            self.assertEqual(len(claude["hooks"]["Stop"]), 2)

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

    def test_pre_invocation_injects_fts5_context_for_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'PreInvVault'\n")
            _write(
                vault / "wiki" / "architecture.md",
                "# Retrieval Architecture\nMetis stores SQLite FTS5 outside the vault.\n",
            )
            _write(
                vault / "02-projects" / "roadmap.md",
                "# Roadmap\nAutomatic context injection happens before every turn.\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                # Antigravity contract (`lastUserInput` -> `injectSteps` + `terminationBehavior: ""`).
                agy_out = handle_pre_invocation(
                    {
                        "cwd": str(vault),
                        "lastUserInput": "  SQLite FTS5 retrieval  ",
                        "invocationNum": 0,
                    },
                    adapter="antigravity",
                )
                self.assertEqual(agy_out.get("terminationBehavior"), "")
                steps = agy_out["injectSteps"]
                self.assertEqual(len(steps), 1)
                msg = steps[0]["systemMessage"]["systemMessage"]
                self.assertIn("# Metis Relevant Context", msg)
                self.assertIn("wiki/architecture.md", msg)
                self.assertIn("Retrieval Architecture", msg)

                # Claude Code contract (`prompt` -> `hookSpecificOutput.hookEventName == UserPromptSubmit`).
                claude_out = handle_pre_invocation(
                    {
                        "cwd": str(vault),
                        "prompt": "Automatic context injection",
                    },
                    adapter="claude",
                )
                specific = claude_out["hookSpecificOutput"]
                self.assertEqual(specific["hookEventName"], "UserPromptSubmit")
                self.assertIn("02-projects/roadmap.md", specific["additionalContext"])

                # Hermes CLI bridge contract (`query`).
                hermes_out = handle_pre_invocation(
                    {"cwd": str(vault), "query": "SQLite"},
                    adapter="hermes",
                )
                self.assertIn("wiki/architecture.md", hermes_out["context"])

                # Empty/short/non-string queries return {} cleanly.
                for bad_payload in (
                    {"cwd": str(vault), "lastUserInput": ""},
                    {"cwd": str(vault), "lastUserInput": "a"},
                    {"cwd": str(vault), "lastUserInput": " x "},
                    {"cwd": str(vault), "lastUserInput": 12345},
                    {"cwd": str(vault), "prompt": ["not", "a", "string"]},
                ):
                    self.assertEqual(
                        handle_pre_invocation(bad_payload, adapter="antigravity"),
                        {},
                    )

    def test_pre_invocation_privacy_hard_boundary_and_custom_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "[paths]\nwiki = 'kb'\nprivate = 'vault-secret'\n"
                "[privacy]\nexclude_paths = ['restricted']\n",
            )
            _write(
                vault / "vault-secret" / "secret.md",
                "# Vault Secret\nTopSecretPreInvToken999\n",
            )
            _write(
                vault / "restricted" / "extra.md",
                "# Restricted\nExcludedFolderToken777\n",
            )
            _write(
                vault / "kb" / "hidden.md",
                "---\nvisibility: private\n---\n# Hidden\nFrontmatterSecretToken888\n",
            )
            mutable = _write(
                vault / "kb" / "public-note.md",
                "# Public Knowledge\nPublicLaunchKeyword111 and SharedTopic555\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                index_vault(cfg)

                # Private dir, excluded path, and visibility: private frontmatter never inject.
                for secret_query in (
                    "TopSecretPreInvToken999",
                    "ExcludedFolderToken777",
                    "FrontmatterSecretToken888",
                ):
                    self.assertEqual(
                        handle_pre_invocation(
                            {"cwd": str(vault), "lastUserInput": secret_query},
                            adapter="antigravity",
                        ),
                        {},
                    )

                # Custom config paths work with zero hardcoding for public notes.
                ok_out = handle_pre_invocation(
                    {"cwd": str(vault), "prompt": "PublicLaunchKeyword111"},
                    adapter="claude",
                )
                self.assertIn("kb/public-note.md", ok_out["hookSpecificOutput"]["additionalContext"])

                # Flip previously public note to visibility: private.
                _write(
                    mutable,
                    "---\nvisibility: private\n---\n# Public Knowledge\nPublicLaunchKeyword111\n",
                )

                # Both auto_sync=False (stale DB) and auto_sync=True must emit {} with zero leak.
                self.assertEqual(
                    handle_pre_invocation(
                        {"cwd": str(vault), "lastUserInput": "PublicLaunchKeyword111"},
                        adapter="antigravity",
                        auto_sync=False,
                    ),
                    {},
                )
                self.assertEqual(
                    handle_pre_invocation(
                        {"cwd": str(vault), "lastUserInput": "PublicLaunchKeyword111"},
                        adapter="antigravity",
                        auto_sync=True,
                    ),
                    {},
                )

    def test_pre_invocation_strict_token_budget_and_config_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "[retrieval]\nmax_tokens = 2000\npre_invocation_max_tokens = 95\n",
            )
            for idx in range(5):
                _write(
                    vault / "wiki" / f"doc-{idx}.md",
                    f"# Document {idx}\n" + ("architecture retrieval knowledge graph " * 35),
                )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)

                # Config `[retrieval].pre_invocation_max_tokens` is respected.
                ctx_cfg = build_pre_invocation_context(cfg, "architecture retrieval")
                self.assertTrue(ctx_cfg)
                self.assertLessEqual(estimate_tokens(ctx_cfg), 95)

                # Default budget uses min(pre_invocation_max_tokens, max_tokens).
                _write(
                    vault / CONFIG_FILENAME,
                    "[retrieval]\nmax_tokens = 60\npre_invocation_max_tokens = 800\n",
                )
                cfg_capped = load_config(vault, require_file=True)
                ctx_capped = build_pre_invocation_context(cfg_capped, "architecture retrieval")
                self.assertTrue(ctx_capped)
                self.assertLessEqual(estimate_tokens(ctx_capped), 60)

                # Tight explicit budgets strictly satisfy estimate_tokens(rendered) <= budget.
                for tight_budget in (40, 80):
                    ctx_tight = build_pre_invocation_context(
                        cfg,
                        "architecture retrieval",
                        max_tokens=tight_budget,
                    )
                    self.assertTrue(ctx_tight)
                    self.assertLessEqual(estimate_tokens(ctx_tight), tight_budget)

                # Non-positive or header-only budgets return empty string cleanly.
                self.assertEqual(build_pre_invocation_context(cfg, "architecture", max_tokens=0), "")
                self.assertEqual(build_pre_invocation_context(cfg, "architecture", max_tokens=5), "")

                # CLI --max-tokens 40 strictly bounds output too.
                out = io.StringIO()
                payload = json.dumps({"cwd": str(vault), "lastUserInput": "architecture retrieval"})
                with mock.patch("sys.stdin", io.StringIO(payload)), redirect_stdout(out):
                    rc = cli_main(
                        [
                            "hook",
                            "pre-invocation",
                            "--adapter",
                            "antigravity",
                            "--max-tokens",
                            "40",
                        ]
                    )
                self.assertEqual(rc, 0)
                cli_data = json.loads(out.getvalue())
                injected = cli_data["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertLessEqual(estimate_tokens(injected), 40)

    def test_pre_invocation_invocation_num_guard_and_bool_edge_case(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'LoopGuard'\n")
            _write(vault / "wiki" / "topic.md", "# Topic\nUniqueGuardKeyword42\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                # invocationNum: 0 (0-based first model call of the turn) injects normally.
                out0 = handle_pre_invocation(
                    {
                        "cwd": str(vault),
                        "lastUserInput": "UniqueGuardKeyword42",
                        "invocationNum": 0,
                    },
                    adapter="antigravity",
                )
                self.assertIn("injectSteps", out0)

                # invocationNum >= 1 returns {} immediately (anti-spam across tool loops).
                for num in (1, 2, 3):
                    self.assertEqual(
                        handle_pre_invocation(
                            {
                                "cwd": str(vault),
                                "lastUserInput": "UniqueGuardKeyword42",
                                "invocationNum": num,
                            },
                            adapter="antigravity",
                        ),
                        {},
                    )

                # invocationNum: True (bool subclass of int) must not crash and handles cleanly.
                out_bool = handle_pre_invocation(
                    {
                        "cwd": str(vault),
                        "lastUserInput": "UniqueGuardKeyword42",
                        "invocationNum": True,
                    },
                    adapter="antigravity",
                )
                self.assertIn("injectSteps", out_bool)

    def test_pre_invocation_no_match_silence_and_cli_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'SilenceVault'\n")
            _write(vault / "wiki" / "notes.md", "# Notes\nPython stdlib only.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                # Unmatched query returns {} with zero empty boilerplate.
                out_empty = handle_pre_invocation(
                    {"cwd": str(vault), "lastUserInput": "unmatched_xylophone_999"},
                    adapter="antigravity",
                )
                self.assertEqual(out_empty, {})
                self.assertEqual(format_pre_invocation_output("   ", adapter="claude"), {})

                # Invalid stdin JSON -> CLI exits 0 and emits {}.
                out_bad_json = io.StringIO()
                with mock.patch("sys.stdin", io.StringIO("{not valid json")), redirect_stdout(out_bad_json):
                    rc_bad = cli_main(["hook", "pre-invocation", "--adapter", "claude", "--vault", str(vault)])
                self.assertEqual(rc_bad, 0)
                self.assertEqual(json.loads(out_bad_json.getvalue()), {})

                # Broken config.toml -> CLI fails open with exit 0, {} on stdout, warning on stderr.
                _write(vault / CONFIG_FILENAME, "[broken toml")
                out_broken = io.StringIO()
                err_broken = io.StringIO()
                stdin_ok = json.dumps({"cwd": str(vault), "lastUserInput": "Python stdlib"})
                with (
                    mock.patch("sys.stdin", io.StringIO(stdin_ok)),
                    redirect_stdout(out_broken),
                    redirect_stderr(err_broken),
                ):
                    rc_broken = cli_main(["hook", "pre-invocation", "--adapter", "antigravity", "--vault", str(vault)])
                self.assertEqual(rc_broken, 0)
                self.assertEqual(json.loads(out_broken.getvalue()), {})
                self.assertIn("warning", err_broken.getvalue().lower())

    def test_cli_setup_warms_fts5_outside_vault_and_probes_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'SetupVault'\n")
            _write(vault / "wiki" / "guide.md", "# Setup Guide\nMetis hooks and search.\n")
            _write(vault / "private" / "diary.md", "# Diary\nPrivateDiarySecret321\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli_main(
                        [
                            "setup",
                            "--vault",
                            str(vault),
                            "--adapter",
                            "all",
                            "--python",
                            sys.executable,
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                data = json.loads(out.getvalue())
                self.assertEqual(data["vault_root"], str(vault.resolve()))
                self.assertEqual(len(data["installed"]), 7)
                self.assertEqual(
                    data["events"]["antigravity"],
                    ["SessionStart", "PreInvocation", "Stop"],
                )
                self.assertEqual(
                    data["events"]["claude"],
                    ["SessionStart", "UserPromptSubmit", "Stop", "PreCompact"],
                )
                self.assertEqual(
                    data["events"]["codex"],
                    ["SessionStart", "UserPromptSubmit", "Stop"],
                )
                self.assertEqual(
                    data["events"]["hermes"],
                    ["session:start", "agent:end", "session:end"],
                )
                self.assertEqual(data["index_stats"]["total_indexed"], 1)
                self.assertEqual(data["warnings"], [])

                # Search DB lives outside the vault; zero sqlite files inside vault.
                db_path = Path(data["index_stats"]["db_path"])
                self.assertTrue(db_path.is_file())
                with self.assertRaises(ValueError):
                    db_path.resolve().relative_to(vault.resolve())
                self.assertEqual(list(vault.rglob("*.sqlite*")), [])

                # Installed hook files include all 3 events.
                agy = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
                self.assertIn("PreInvocation", agy[ANTIGRAVITY_HOOK_KEY])
                claude = json.loads((vault / ".claude" / "settings.json").read_text(encoding="utf-8"))
                self.assertIn("UserPromptSubmit", claude["hooks"])

                # Non-importable / nonexistent Python emits warning without failing setup.
                warn_res = setup_vault_hooks(
                    vault,
                    adapters=("antigravity",),
                    python_cmd="nonexistent-python-interpreter-xyz",
                    sync_index=False,
                    require_config=True,
                )
                self.assertIsNone(warn_res["index_stats"])
                self.assertEqual(len(warn_res["warnings"]), 1)
                self.assertIn("pip install -e", warn_res["warnings"][0])

                # Text mode `--no-index` prints summary + warning to stderr and exits 0.
                txt_out = io.StringIO()
                txt_err = io.StringIO()
                with redirect_stdout(txt_out), redirect_stderr(txt_err):
                    rc_txt = cli_main(
                        [
                            "setup",
                            "--vault",
                            str(vault),
                            "--adapter",
                            "claude",
                            "--python",
                            "nonexistent-python-interpreter-xyz",
                            "--no-index",
                        ]
                    )
                self.assertEqual(rc_txt, 0)
                self.assertIn("Enabled events:", txt_out.getvalue())
                self.assertIn("UserPromptSubmit", txt_out.getvalue())
                self.assertIn("Index sync skipped.", txt_out.getvalue())
                self.assertIn("pip install -e", txt_err.getvalue())

                # `--strict` fails with exit code 2 when config.toml is missing.
                empty_vault = Path(tmp) / "no-config-vault"
                empty_vault.mkdir()
                strict_err = io.StringIO()
                with redirect_stderr(strict_err):
                    rc_strict = cli_main(["setup", "--vault", str(empty_vault), "--strict"])
                self.assertEqual(rc_strict, 2)
                self.assertIn("error:", strict_err.getvalue())

    def test_python_cmd_quoting_whitespace_and_unbalanced_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'QuoteVault'\n")

            # Spaces in executable path must be double-quoted in generated hook commands.
            spaced = r"C:\Program Files\Python313\python.exe"
            install_hooks(vault, adapters=("antigravity", "claude"), python_cmd=spaced)
            agy = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            claude = json.loads((vault / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertTrue(
                agy[ANTIGRAVITY_HOOK_KEY]["PreInvocation"][0]["command"].startswith(f'"{spaced}" -P -m metis')
            )
            self.assertTrue(
                # Claude Code runs hooks in Git Bash on Windows: forward slashes only (#33).
                claude["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"].startswith(
                    '"C:/Program Files/Python313/python.exe" -P -m metis'
                )
            )

            # Multi-token launcher like "py -3" stays unquoted; whitespace-only falls back to default.
            install_hooks(vault, adapters=("antigravity",), python_cmd="py -3")
            agy_py = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            self.assertTrue(
                agy_py[ANTIGRAVITY_HOOK_KEY]["PreInvocation"][0]["command"].startswith("py -3 -P -m metis")
            )

            install_hooks(vault, adapters=("antigravity",), python_cmd="   ")
            agy_ws = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            self.assertFalse(
                agy_ws[ANTIGRAVITY_HOOK_KEY]["PreInvocation"][0]["command"].startswith(" ")
            )

            # Unbalanced quotes in python_cmd must produce a warning, never an uncaught ValueError.
            res = setup_vault_hooks(
                vault,
                adapters=("antigravity",),
                python_cmd='python "unclosed',
                sync_index=False,
                require_config=True,
            )
            self.assertTrue(any("could not be parsed" in w for w in res["warnings"]))

    def test_fail_open_encoding_agents_cwd_and_missing_config_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            agents_dir = vault / ".agents"
            agents_dir.mkdir(parents=True)
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'Türkçe — Kasa'\n")
            _write(
                vault / "wiki" / "ozet.md",
                "# Öğrenme — Şifre Politikası\nTürkçe karakterler ğşüöçı güvenli şekilde aktarılır.\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                # 1) Hook discovery works when Antigravity runs with cwd=<vault>/.agents (no workspacePaths).
                out_agy = handle_pre_invocation(
                    {"cwd": str(agents_dir), "lastUserInput": "şifre öğrenme", "invocationNum": 0},
                    adapter="antigravity",
                )
                self.assertIn("injectSteps", out_agy)

                # Float / string invocationNum >= 1 skipped; NUL byte cwd fails open cleanly.
                for num in ("1", 1.0, "2", 2.0):
                    self.assertEqual(
                        handle_pre_invocation(
                            {"cwd": str(agents_dir), "lastUserInput": "şifre", "invocationNum": num},
                            adapter="antigravity",
                        ),
                        {},
                    )
                self.assertEqual(
                    handle_pre_invocation(
                        {"cwd": "bad\x00path", "lastUserInput": "şifre"},
                        adapter="antigravity",
                    ),
                    {},
                )

                # 2) Pure-ASCII JSON stdout prevents UnicodeEncodeError on cp1252/ASCII pipes.
                buf = io.StringIO()
                payload_str = json.dumps({"cwd": str(agents_dir), "lastUserInput": "şifre öğrenme"})
                with mock.patch("sys.stdin", io.StringIO(payload_str)), redirect_stdout(buf):
                    rc = cli_main(["hook", "pre-invocation", "--adapter", "antigravity"])
                self.assertEqual(rc, 0)
                raw_stdout = buf.getvalue()
                raw_stdout.encode("ascii")  # Must be 100% ASCII-safe.
                parsed = json.loads(raw_stdout)
                self.assertIn("Şifre", parsed["injectSteps"][0]["systemMessage"]["systemMessage"])

                # 3) Non-UTF-8 stdin fails open cleanly with exit 0 and `{}`.
                class _BadStdin:
                    def isatty(self) -> bool:
                        return False

                    def read(self) -> str:
                        raise UnicodeDecodeError("utf-8", b"\xff\xfe", 0, 1, "invalid byte")

                buf_bad = io.StringIO()
                with mock.patch("sys.stdin", _BadStdin()), redirect_stdout(buf_bad):
                    rc_bad = cli_main(["hook", "pre-invocation", "--adapter", "claude", "--vault", str(vault)])
                self.assertEqual(rc_bad, 0)
                self.assertEqual(json.loads(buf_bad.getvalue()), {})

                # 4) setup_vault_hooks warns when config.toml is missing.
                bare_vault = Path(tmp) / "bare"
                bare_vault.mkdir()
                res_bare = setup_vault_hooks(
                    bare_vault,
                    adapters=("antigravity",),
                    python_cmd=sys.executable,
                    sync_index=False,
                )
                self.assertTrue(any("No config.toml found" in w for w in res_bare["warnings"]))

    def test_adapters_normalize_turn_signals_and_double_quote_windows_paths(self) -> None:
        # Antigravity translates 0-based `invocationNum` into harness-agnostic `is_first_turn`.
        agy = AntigravityAdapter()
        ev0 = agy.parse_pre_invocation({"lastUserInput": "hello", "invocationNum": 0})
        ev1 = agy.parse_pre_invocation({"lastUserInput": "hello", "invocationNum": 1})
        ev2 = agy.parse_pre_invocation({"lastUserInput": "hello", "invocationNum": 2})
        ev_missing = agy.parse_pre_invocation({"lastUserInput": "hello"})
        self.assertTrue(ev0.is_first_turn)
        self.assertFalse(ev1.is_first_turn)
        self.assertFalse(ev2.is_first_turn)
        self.assertTrue(ev_missing.is_first_turn)
        self.assertEqual(ev0.query, "hello")

        # Claude Code UserPromptSubmit always yields is_first_turn=True; HermesAdapter reads is_first_turn directly.
        claude = ClaudeAdapter()
        ev_c = claude.parse_pre_invocation({"prompt": "find notes"})
        self.assertTrue(ev_c.is_first_turn)
        self.assertEqual(ev_c.query, "find notes")

        hermes = HermesAdapter()
        ev_h = hermes.parse_pre_invocation({"query": "find notes", "is_first_turn": False})
        self.assertFalse(ev_h.is_first_turn)

        # Single-quoted spaced Windows path is normalized to double quotes (never shlex single quotes).
        single_quoted = r"'C:\Program Files\Python313\python.exe'"
        formatted = format_python_command_for_shell(single_quoted)
        self.assertEqual(formatted, r'"C:\Program Files\Python313\python.exe"')
        self.assertFalse(formatted.startswith("'"))

        # _configure_hook_stdio calls reconfigure(encoding='utf-8', errors='replace') when present.
        calls: list[tuple[str | None, str | None]] = []

        class _FakeStream:
            def reconfigure(self, *, encoding: str | None = None, errors: str | None = None) -> None:
                calls.append((encoding, errors))

        with (
            mock.patch("sys.stdin", _FakeStream()),
            mock.patch("sys.stdout", _FakeStream()),
            mock.patch("sys.stderr", _FakeStream()),
        ):
            _configure_hook_stdio()
        self.assertEqual(
            calls,
            [("utf-8", "replace"), ("utf-8", "replace"), ("utf-8", "replace")],
        )

    def test_default_python_prefers_sys_executable_for_isolated_pipx_uv_installs(self) -> None:
        # Active interpreter (`sys.executable`) is used by default so isolated pipx/uv/venv installs work.
        self.assertEqual(default_python_command(), sys.executable)

        # Spaced isolated venv path (e.g. Windows pipx venv under a spaced username) is safely double-quoted.
        fake_pipx_py = r"C:\Users\Jane Doe\.local\pipx\venvs\metis\Scripts\python.exe"
        with mock.patch("metis.adapters.sys.executable", fake_pipx_py):
            self.assertEqual(default_python_command(), fake_pipx_py)
            self.assertEqual(format_python_command_for_shell(None), f'"{fake_pipx_py}"')

            with tempfile.TemporaryDirectory() as tmp:
                vault = Path(tmp) / "pipx-vault"
                _write(vault / CONFIG_FILENAME, "[vault]\nname = 'PipxVault'\n")
                install_hooks(vault, adapters=("antigravity", "claude", "codex", "hermes"))

                agy = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
                claude = json.loads((vault / ".claude" / "settings.json").read_text(encoding="utf-8"))
                codex = json.loads((vault / ".codex" / "hooks.json").read_text(encoding="utf-8"))
                hermes_skill = (vault / ".hermes" / "skills" / "metis-memory" / "SKILL.md").read_text(encoding="utf-8")

                expected_prefix = f'"{fake_pipx_py}" -P -m metis hook '
                self.assertTrue(agy[ANTIGRAVITY_HOOK_KEY]["SessionStart"][0]["command"].startswith(expected_prefix))
                self.assertTrue(
                    claude["hooks"]["SessionStart"][0]["hooks"][0]["command"].startswith(
                        expected_prefix.replace("\\", "/")
                    )
                )
                self.assertTrue(codex["hooks"]["SessionStart"][0]["hooks"][0]["command"].startswith(expected_prefix))
                self.assertIn(expected_prefix, hermes_skill)

        # Empty sys.executable falls back to OS launcher cleanly.
        with mock.patch("metis.adapters.sys.executable", ""):
            expected_fallback = "python" if sys.platform == "win32" else "python3"
            self.assertEqual(default_python_command(), expected_fallback)
            self.assertEqual(format_python_command_for_shell(None), expected_fallback)

    def test_non_utf8_stdin_encoding_preserves_turkish_utf8_in_stop_and_pre_invocation(self) -> None:
        """Regression test: Windows cp1252/cp1254 stdin must never mojibake UTF-8 hook payloads."""
        turkish_phrase = "Öğrenme günlüğü: Türkçe karakterler ğşüöçıĞŞÜÖÇİ şifre politikası"
        repo_root = str(Path(__file__).resolve().parents[1])

        class _NoReconfigureWrapper:
            """Simulates a non-UTF-8 stdin wrapper whose `reconfigure` is unavailable."""

            def __init__(self, raw_bytes: bytes, encoding: str) -> None:
                self._inner = io.TextIOWrapper(io.BytesIO(raw_bytes), encoding=encoding)
                self.buffer = self._inner.buffer

            def isatty(self) -> bool:
                return False

            def read(self) -> str:
                return self._inner.read()

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'Türkçe Kasa'\n[hooks]\nstream_trace = true\n")
            _write(
                vault / "wiki" / "guvenlik.md",
                f"# Güvenlik — Şifre Politikası\n{turkish_phrase}\n",
            )

            with mock.patch.dict(
                os.environ,
                {STATE_DIR_ENV_VAR: str(state_dir), "METIS_DEVICE_ID": "winbox"},
            ):
                # 1) In-process: even when reconfigure is absent on cp1252 & cp1254 wrappers,
                #    hook stdin decodes raw UTF-8 bytes without mojibake (with and without BOM).
                for enc, prefix in (("cp1252", b""), ("cp1254", b"\xef\xbb\xbf")):
                    stop_payload = json.dumps(
                        {
                            "cwd": str(vault),
                            "session_id": f"sess-{enc}",
                            "last_assistant_message": f"[{enc}] {turkish_phrase}",
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    out_stop = io.StringIO()
                    with (
                        mock.patch("sys.stdin", _NoReconfigureWrapper(prefix + stop_payload, enc)),
                        redirect_stdout(out_stop),
                    ):
                        rc_stop = cli_main(["hook", "stop", "--adapter", "claude", "--vault", str(vault)])
                    self.assertEqual(rc_stop, 0)
                    self.assertEqual(json.loads(out_stop.getvalue()), {})

                    pre_payload = json.dumps(
                        {"cwd": str(vault), "prompt": "şifre öğrenme ğşüöçı"},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    out_pre = io.StringIO()
                    with (
                        mock.patch("sys.stdin", _NoReconfigureWrapper(prefix + pre_payload, enc)),
                        redirect_stdout(out_pre),
                    ):
                        rc_pre = cli_main(
                            ["hook", "pre-invocation", "--adapter", "claude", "--vault", str(vault)]
                        )
                    self.assertEqual(rc_pre, 0)
                    parsed_pre = json.loads(out_pre.getvalue())
                    ctx_text = parsed_pre["hookSpecificOutput"]["additionalContext"]
                    self.assertIn("Şifre Politikası", ctx_text)
                    self.assertIn("ğşüöçıĞŞÜÖÇİ", ctx_text)

                stream_files = list((vault / "stream").glob("*-winbox.md"))
                self.assertEqual(len(stream_files), 1)
                stream_text = stream_files[0].read_text(encoding="utf-8")
                self.assertIn(f"[cp1252] {turkish_phrase}", stream_text)
                self.assertIn(f"[cp1254] {turkish_phrase}", stream_text)

                # 2) Subprocess: real Python process started with non-UTF-8 default encoding
                #    (PYTHONUTF8=0, PYTHONIOENCODING=cp1252 and cp1254).
                for enc in ("cp1252", "cp1254"):
                    env = os.environ.copy()
                    env["PYTHONUTF8"] = "0"
                    env["PYTHONIOENCODING"] = enc
                    env["PYTHONPATH"] = (
                        f"{repo_root}{os.pathsep}{env['PYTHONPATH']}"
                        if env.get("PYTHONPATH")
                        else repo_root
                    )
                    env[STATE_DIR_ENV_VAR] = str(state_dir)
                    env["METIS_DEVICE_ID"] = f"sub-{enc}"

                    stop_bytes = json.dumps(
                        {
                            "cwd": str(vault),
                            "session_id": f"sub-{enc}",
                            "summary": f"[sub-{enc}] {turkish_phrase}",
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    proc_stop = subprocess.run(
                        [sys.executable, "-m", "metis", "hook", "stop", "--adapter", "hermes", "--vault", str(vault)],
                        input=stop_bytes,
                        capture_output=True,
                        env=env,
                        check=False,
                    )
                    self.assertEqual(proc_stop.returncode, 0, proc_stop.stderr.decode("utf-8", errors="replace"))
                    sub_stream = list((vault / "stream").glob(f"*-sub-{enc}.md"))
                    self.assertEqual(len(sub_stream), 1)
                    self.assertIn(f"[sub-{enc}] {turkish_phrase}", sub_stream[0].read_text(encoding="utf-8"))

                    pre_bytes = json.dumps(
                        {"cwd": str(vault), "lastUserInput": "şifre öğrenme günlüğü", "invocationNum": 0},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    proc_pre = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "metis",
                            "hook",
                            "pre-invocation",
                            "--adapter",
                            "antigravity",
                            "--vault",
                            str(vault),
                        ],
                        input=pre_bytes,
                        capture_output=True,
                        env=env,
                        check=False,
                    )
                    self.assertEqual(proc_pre.returncode, 0, proc_pre.stderr.decode("utf-8", errors="replace"))
                    parsed_sub = json.loads(proc_pre.stdout.decode("ascii"))
                    injected = parsed_sub["injectSteps"][0]["systemMessage"]["systemMessage"]
                    self.assertIn("Şifre Politikası", injected)
                    self.assertIn("ğşüöçıĞŞÜÖÇİ", injected)

                # 3) Closed stdin fails open silently with exit 0, `{}` JSON, and empty stderr.
                closed_in = io.TextIOWrapper(io.BytesIO(b"{}"), encoding="utf-8")
                closed_in.close()
                out_closed = io.StringIO()
                err_closed = io.StringIO()
                with (
                    mock.patch("sys.stdin", closed_in),
                    redirect_stdout(out_closed),
                    redirect_stderr(err_closed),
                ):
                    rc_closed = cli_main(["hook", "stop", "--adapter", "claude", "--vault", str(vault)])
                self.assertEqual(rc_closed, 0)
                self.assertEqual(json.loads(out_closed.getvalue()), {})
                self.assertEqual(err_closed.getvalue(), "")

    def test_stop_require_checkpoint_on_edit_default_true_opt_out_and_validation(self) -> None:
        import metis
        from metis.config import (
            DEFAULT_REQUIRE_CHECKPOINT_ON_EDIT,
            ConfigError,
            render_default_config_toml,
        )

        self.assertTrue(DEFAULT_REQUIRE_CHECKPOINT_ON_EDIT)
        self.assertIs(metis.DEFAULT_REQUIRE_CHECKPOINT_ON_EDIT, DEFAULT_REQUIRE_CHECKPOINT_ON_EDIT)
        self.assertIn("require_checkpoint_on_edit = true", render_default_config_toml())

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'DefaultOn'\n")
            edited = _write(vault / "wiki" / "note.md", "# Note\nUpdated.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                self.assertFalse(cfg.hooks.stream_trace)
                self.assertTrue(cfg.hooks.require_checkpoint_on_edit)

                # Default True: blocks once on uncheckpointed edit without writing a stream trace.
                out_block = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-default-1",
                        "last_assistant_message": "Edited wiki/note.md",
                        "edited_files": [str(edited)],
                    },
                    adapter="claude",
                    device_slug="dev1",
                )
                self.assertEqual(out_block.get("decision"), "block")
                self.assertIn("metis checkpoint --session sess-default-1", out_block.get("reason", ""))
                self.assertFalse((vault / "stream").exists())

                # Second attempt on the same edit batch allows cleanly (single-turn anti-loop guard).
                out_second = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-default-1",
                        "last_assistant_message": "Edited wiki/note.md",
                        "edited_files": [str(edited)],
                    },
                    adapter="claude",
                    device_slug="dev1",
                )
                self.assertEqual(out_second, {})

                # Explicit opt-out (`require_checkpoint_on_edit = false`): stays silent even with uncheckpointed edits.
                _write(
                    vault / CONFIG_FILENAME,
                    "[vault]\nname = 'DefaultOn'\n[hooks]\nrequire_checkpoint_on_edit = false\n",
                )
                cfg_off = load_config(vault, require_file=True)
                self.assertFalse(cfg_off.hooks.require_checkpoint_on_edit)
                out_off = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-off-1",
                        "last_assistant_message": "Edited wiki/note.md",
                        "edited_files": [str(edited)],
                    },
                    adapter="claude",
                    device_slug="dev1",
                )
                self.assertEqual(out_off, {})
                self.assertFalse((vault / "stream").exists())

            # Non-boolean values must fail config validation.
            _write(vault / CONFIG_FILENAME, '[hooks]\nrequire_checkpoint_on_edit = "yes"\n')
            with self.assertRaises(ConfigError):
                load_config(vault, require_file=True)
            _write(vault / CONFIG_FILENAME, '[hooks]\nstream_trace = "yes"\n')
            with self.assertRaises(ConfigError):
                load_config(vault, require_file=True)

    def test_stop_require_checkpoint_on_edit_gate_lifecycle_adapters_and_anti_loop(self) -> None:
        from datetime import timedelta
        from metis.checkpoints import record_checkpoint

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            outside = Path(tmp) / "outside.md"
            _write(outside, "# External\n")
            _write(
                vault / CONFIG_FILENAME,
                "[vault]\nname = 'GateVault'\n[hooks]\nstream_trace = true\nrequire_checkpoint_on_edit = true\n",
            )
            note_path = _write(vault / "wiki" / "plan.md", "# Plan\nInitial.\n")
            priv_path = _write(vault / "private" / "secret.md", "# Secret\nHidden.\n")

            t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
            t_edit = t0 + timedelta(seconds=30)
            t_cp_before = t0 + timedelta(seconds=10)
            t_cp_after = t0 + timedelta(seconds=60)

            os.utime(note_path, (t0.timestamp() - 60, t0.timestamp() - 60))
            os.utime(priv_path, (t0.timestamp() - 60, t0.timestamp() - 60))

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                self.assertTrue(cfg.hooks.require_checkpoint_on_edit)

                # 1) No edits in session (and external edits outside vault) -> allow silently.
                handle_session_start(
                    {"cwd": str(vault), "session_id": "sess-noedit"},
                    adapter="claude",
                    now=t0,
                )
                out_noedit = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-noedit",
                        "last_assistant_message": "Just answered a question.",
                        "edited_files": [str(outside)],
                    },
                    adapter="claude",
                    now=t_edit,
                    device_slug="dev2",
                )
                self.assertEqual(out_noedit, {})

                # 2) Edit occurred (tool_calls) + no checkpoint -> blocks & still records stream trace!
                os.utime(note_path, (t_edit.timestamp(), t_edit.timestamp()))
                out_block_claude = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-edit-1",
                        "last_assistant_message": "Updated wiki/plan.md",
                        "tool_calls": [
                            {"name": "Edit", "input": {"file_path": str(note_path)}},
                        ],
                    },
                    adapter="claude",
                    now=t_edit,
                    device_slug="dev2",
                )
                self.assertEqual(out_block_claude.get("decision"), "block")
                reason = out_block_claude.get("reason", "")
                self.assertIn("metis checkpoint --session sess-edit-1 --harness claude", reason)
                self.assertIn("--ref wiki/plan.md", reason)
                # Normal stream trace must still have been written.
                stream_txt = (vault / "stream" / "2026-12-08-dev2.md").read_text(encoding="utf-8")
                self.assertIn("Updated wiki/plan.md", stream_txt)

                # 3) Infinite-loop protection Layer 1 (`stop_hook_active: true`) -> allows immediately.
                out_cont = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-edit-1",
                        "stop_hook_active": True,
                        "edited_files": [str(note_path)],
                    },
                    adapter="claude",
                    now=t_edit,
                    device_slug="dev2",
                )
                self.assertEqual(out_cont, {})

                # 4) Infinite-loop protection Layer 2 (single-turn guard even without stop_hook_active) -> allows!
                out_retry = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-edit-1",
                        "edited_files": [str(note_path)],
                    },
                    adapter="claude",
                    now=t_edit,
                    device_slug="dev2",
                )
                self.assertEqual(out_retry, {})

                # 5) Stale checkpoint BEFORE edit still blocks; checkpoint AFTER edit allows!
                record_checkpoint(
                    cfg,
                    summary="Earlier work before edit",
                    harness="codex",
                    session="sess-edit-2",
                    now=t_cp_before,
                )
                out_stale_cp = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-edit-2",
                        "edited_files": ["wiki/plan.md"],
                        "last_edit_at": t_edit.isoformat(),
                    },
                    adapter="codex",
                    now=t_edit,
                    device_slug="dev2",
                )
                self.assertEqual(out_stale_cp.get("decision"), "block")
                self.assertIn("--harness codex", out_stale_cp.get("reason", ""))

                record_checkpoint(
                    cfg,
                    summary="Updated wiki/plan.md after edit",
                    harness="codex",
                    session="sess-edit-2",
                    refs=("wiki/plan.md",),
                    now=t_cp_after,
                )
                out_after_cp = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-edit-2",
                        "edited_files": ["wiki/plan.md"],
                        "last_edit_at": t_edit.isoformat(),
                    },
                    adapter="codex",
                    now=t_cp_after,
                    device_slug="dev2",
                )
                self.assertEqual(out_after_cp, {})

                # 6) Automatic mtime detection via SessionStart watermark + Antigravity/Hermes block formats.
                t_s3 = t_cp_after + timedelta(seconds=30)
                t_s3_edit = t_s3 + timedelta(seconds=10)
                handle_session_start(
                    {"cwd": str(vault), "conversationId": "agy-sess-3"},
                    adapter="antigravity",
                    now=t_s3,
                )
                os.utime(note_path, (t_s3_edit.timestamp(), t_s3_edit.timestamp()))
                out_agy = handle_stop(
                    {
                        "cwd": str(vault),
                        "conversationId": "agy-sess-3",
                        "lastUserInput": "Save architecture notes",
                    },
                    adapter="antigravity",
                    now=t_s3_edit,
                    device_slug="dev2",
                )
                self.assertEqual(out_agy.get("decision"), "continue")
                self.assertEqual(set(out_agy.keys()), {"decision", "reason"})
                self.assertNotIn("injectSteps", out_agy)
                self.assertIn("--harness antigravity", out_agy["reason"])

                # Hermes block format + transcript_path detection + private path never leaked in --ref!
                transcript_file = Path(tmp) / "transcript.jsonl"
                _write(
                    transcript_file,
                    json.dumps(
                        {
                            "timestamp": t_s3_edit.isoformat(),
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "name": "write_file",
                                        "input": {"file_path": str(priv_path)},
                                    }
                                ]
                            },
                        }
                    )
                    + "\n",
                )
                out_hermes = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "hermes-priv-4",
                        "transcript_path": str(transcript_file),
                    },
                    adapter="hermes",
                    now=t_s3_edit,
                    device_slug="dev2",
                )
                self.assertEqual(out_hermes.get("adapter"), "hermes")
                self.assertEqual(out_hermes.get("decision"), "block")
                self.assertNotIn("private/secret.md", out_hermes.get("reason", ""))
                self.assertNotIn("secret.md", out_hermes.get("reason", ""))

    def test_stop_require_checkpoint_on_edit_windows_utf8_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "[vault]\nname = 'WinGate'\n[hooks]\nrequire_checkpoint_on_edit = true\n",
            )
            tr_note = _write(vault / "wiki" / "öğrenme-notu.md", "# Öğrenme Notu\nTürkçe içerik.\n")

            env = os.environ.copy()
            env["PYTHONUTF8"] = "0"
            env["PYTHONIOENCODING"] = "cp1254"
            repo_root = str(Path(__file__).resolve().parent.parent)
            env["PYTHONPATH"] = (
                f"{repo_root}{os.pathsep}{env['PYTHONPATH']}"
                if env.get("PYTHONPATH")
                else repo_root
            )
            env[STATE_DIR_ENV_VAR] = str(state_dir)
            env["METIS_DEVICE_ID"] = "win-gate"

            payload_bytes = json.dumps(
                {
                    "cwd": str(vault),
                    "session_id": "win-sess-99",
                    "last_assistant_message": "Türkçe güncelleme: ğşüöçıĞŞÜÖÇİ",
                    "edited_files": [str(tr_note)],
                },
                ensure_ascii=False,
            ).encode("utf-8")

            proc = subprocess.run(
                [sys.executable, "-m", "metis", "hook", "stop", "--adapter", "claude", "--vault", str(vault)],
                input=payload_bytes,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            parsed = json.loads(proc.stdout.decode("ascii"))
            self.assertEqual(parsed.get("decision"), "block")
            self.assertIn("wiki/öğrenme-notu.md", parsed.get("reason", ""))
            self.assertIn("--session win-sess-99 --harness claude", parsed.get("reason", ""))

    def test_session_start_auto_bootstraps_missing_index_and_respects_privacy(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'BootstrapVault'\n")
            _write(vault / "mind" / "memory.md", "# Memory\nPublicMemoryToken123\n")
            _write(vault / "wiki" / "public.md", "# Public Note\nPublicWikiToken456\n")
            _write(vault / "private" / "secret.md", "# Secret\nPrivateFolderSecret789\n")
            _write(
                vault / "wiki" / "hidden.md",
                "---\nvisibility: private\n---\n# Hidden\nPrivateFrontmatterSecret000\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                self.assertFalse(cfg.search_db_path.exists())

                out = handle_session_start(
                    {"cwd": str(vault)},
                    adapter="antigravity",
                )
                self.assertIn("injectSteps", out)
                self.assertTrue(cfg.search_db_path.is_file())

                # Verify public notes are indexed and private notes are strictly excluded.
                conn = sqlite3.connect(str(cfg.search_db_path))
                try:
                    rows = conn.execute("SELECT path, body FROM documents_fts").fetchall()
                finally:
                    conn.close()
                indexed_paths = {r[0] for r in rows}
                indexed_bodies = "\n".join(r[1] for r in rows)
                self.assertIn("wiki/public.md", indexed_paths)
                self.assertNotIn("private/secret.md", indexed_paths)
                self.assertNotIn("wiki/hidden.md", indexed_paths)
                self.assertNotIn("PrivateFolderSecret789", indexed_bodies)
                self.assertNotIn("PrivateFrontmatterSecret000", indexed_bodies)

                # Subsequent SessionStart skips index_vault when search.db already exists.
                with mock.patch("metis.hooks.index_vault") as mock_index:
                    out2 = handle_session_start(
                        {"cwd": str(vault)},
                        adapter="antigravity",
                    )
                self.assertIn("injectSteps", out2)
                mock_index.assert_not_called()

    def test_session_start_bootstrap_is_non_fatal_on_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'SandboxVault'\n")
            _write(vault / "mind" / "memory.md", "# Memory\nStillInjectsContext\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                self.assertFalse(cfg.search_db_path.exists())

                for exc in (PermissionError("sandbox blocked"), OSError("read-only fs")):
                    with mock.patch("metis.hooks.index_vault", side_effect=exc):
                        out = handle_session_start(
                            {"cwd": str(vault)},
                            adapter="claude",
                        )
                    self.assertIn("hookSpecificOutput", out)
                    self.assertIn(
                        "StillInjectsContext",
                        out["hookSpecificOutput"]["additionalContext"],
                    )

    def test_setup_vault_hooks_degrades_gracefully_on_index_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'SandboxSetup'\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                with mock.patch(
                    "metis.hooks.index_vault",
                    side_effect=PermissionError("sandbox denied AppData"),
                ):
                    result = setup_vault_hooks(
                        vault,
                        adapters=("antigravity",),
                        python_cmd=sys.executable,
                        sync_index=True,
                    )
                self.assertIsNone(result["index_stats"])
                self.assertEqual(len(result["installed"]), 1)
                self.assertTrue((vault / ".agents" / "hooks.json").is_file())
                self.assertTrue(
                    any(
                        "SessionStart" in w and "metis index --vault" in w
                        for w in result["warnings"]
                    ),
                    result["warnings"],
                )

    def test_stop_stream_trace_default_off_opt_in_and_gate_independence(self) -> None:
        import metis
        from metis.config import DEFAULT_STREAM_TRACE, render_default_config_toml

        self.assertFalse(DEFAULT_STREAM_TRACE)
        self.assertIs(metis.DEFAULT_STREAM_TRACE, DEFAULT_STREAM_TRACE)
        self.assertIn("stream_trace = false", render_default_config_toml())

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "[vault]\nname = 'TraceToggle'\n[hooks]\nrequire_checkpoint_on_edit = true\n",
            )
            pub_note = _write(vault / "wiki" / "work.md", "# Work\nProgress.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                self.assertFalse(cfg.hooks.stream_trace)
                self.assertFalse(cfg.search_db_path.exists())

                # Default stream_trace = false: no stream/ created, BUT search.db bootstraps and gate still fires!
                out = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-gate-only",
                        "last_assistant_message": "Updated work note.",
                        "edited_files": [str(pub_note)],
                    },
                    adapter="claude",
                    device_slug="dev-off",
                )
                self.assertEqual(out.get("decision"), "block")
                self.assertFalse((vault / "stream").exists())
                self.assertTrue(cfg.search_db_path.is_file())

                # Opt-in stream_trace = true (with gate opted out): Stop writes the stream trace cleanly.
                _write(
                    vault / CONFIG_FILENAME,
                    "[vault]\nname = 'TraceToggle'\n[hooks]\nstream_trace = true\nrequire_checkpoint_on_edit = false\n",
                )
                out_on = handle_stop(
                    {
                        "cwd": str(vault),
                        "session_id": "sess-trace-on",
                        "last_assistant_message": "Completed public milestone.",
                        "edited_files": [str(pub_note)],
                    },
                    adapter="claude",
                    device_slug="dev-on",
                )
                self.assertEqual(out_on, {})
                files = list((vault / "stream").glob("*-dev-on.md"))
                self.assertEqual(len(files), 1)
                self.assertIn("Completed public milestone.", files[0].read_text(encoding="utf-8"))

    def test_record_stop_event_privacy_suppression_and_secret_redaction(self) -> None:
        from metis.adapters import NormalizedStopEvent
        from metis.hooks import record_stop_event

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[vault]\nname = 'PrivStop'\n[paths]\nprivate = 'gizli'\n[privacy]\nexclude_paths = ['areas/health']\n[hooks]\nstream_trace = true\n",
            )
            priv_file = _write(vault / "gizli" / "secret.md", "# Secret\nGIZLI-TEST-991\n")
            excl_file = _write(vault / "areas" / "health" / "log.md", "# Health\nPrivateLog\n")
            fm_priv = _write(
                vault / "wiki" / "hidden.md",
                "---\nvisibility: private\n---\n# Hidden\nFrontmatterSecret\n",
            )
            pub_file = _write(vault / "wiki" / "public.md", "# Public\nClean.\n")
            transcript = _write(
                Path(tmp) / "transcript.jsonl",
                json.dumps({"type": "tool_use", "name": "Read", "input": {"file_path": str(priv_file)}}) + "\n",
            )

            cfg = load_config(vault, require_file=True)
            fixed_now = datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc)

            # 1) Touched/edited private path, exclude_path, visibility: private file, Windows \\?\ path, or transcript -> suppressed.
            win_ext_priv = f"\\\\?\\{priv_file.resolve()}"
            openai_transcript = _write(
                Path(tmp) / "openai-transcript.jsonl",
                json.dumps(
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": json.dumps({"file_path": str(priv_file)}),
                                    },
                                }
                            ]
                        }
                    }
                )
                + "\n",
            )
            for bad_event in (
                NormalizedStopEvent(session_id="s1", summary="Created note", edited_files=(str(priv_file),)),
                NormalizedStopEvent(session_id="s2", summary="Created note", edited_files=("gizli/new.md",)),
                NormalizedStopEvent(session_id="s3", summary="Updated health", edited_files=(str(excl_file),)),
                NormalizedStopEvent(session_id="s4", summary="Edited wiki note", edited_files=(str(fm_priv),)),
                NormalizedStopEvent(session_id="s5", summary="Reviewed notes", transcript_path=str(transcript)),
                NormalizedStopEvent(session_id="s5b", summary="Reviewed notes", transcript_path=str(openai_transcript)),
                NormalizedStopEvent(session_id="s5c", summary="Created note", edited_files=(win_ext_priv,)),
            ):
                self.assertIsNone(
                    record_stop_event(cfg, bad_event, adapter_label="claude", now=fixed_now, device_slug="priv")
                )

            # Raw payload with read-tool (including Antigravity AbsolutePath & dict file entries) -> suppressed.
            for raw_priv_payload in (
                {
                    "session_id": "s6",
                    "last_assistant_message": "Checked your note.",
                    "tool_calls": [{"name": "Read", "input": {"file_path": str(fm_priv)}}],
                },
                {
                    "session_id": "s6b",
                    "lastUserInput": "Checked file",
                    "tool_calls": [{"name": "view_file", "input": {"AbsolutePath": "gizli/secret.md"}}],
                },
                {
                    "session_id": "s6c",
                    "last_assistant_message": "Checked file",
                    "files": [{"path": str(priv_file)}],
                },
            ):
                self.assertIsNone(
                    record_stop_trace(
                        cfg,
                        raw_priv_payload,
                        adapter="antigravity" if "lastUserInput" in raw_priv_payload else "claude",
                        now=fixed_now,
                        device_slug="priv",
                    )
                )
            handle_stop(
                {
                    "cwd": str(vault),
                    "session_id": "s7",
                    "last_assistant_message": "Created gizli/test.md with GIZLI-TEST-991",
                },
                adapter="claude",
                now=fixed_now,
                device_slug="priv",
            )

            # 2) Summary mentioning configured private dir/exclude_path (incl. ./ & full paths), visibility: private/[private], or off the record -> suppressed.
            for sensitive_summary in (
                "Saved note under gizli/diary.md",
                r"Saved note under gizli\diary.md",
                "Saved note under ./gizli",
                r"Saved note under C:\vault\gizli",
                "Updated `gizli` folder",
                "Logged entry in areas/health",
                r"Updated C:\Users\Aki\vault\areas\health",
                "Updated ./areas/health",
                "Added visibility: private frontmatter",
                "Added visibility: [private] frontmatter",
                "Kept this turn off the record as requested",
                "Off-the-record brainstorming",
            ):
                self.assertIsNone(
                    record_stop_event(
                        cfg,
                        NormalizedStopEvent(session_id="s8", summary=sensitive_summary),
                        adapter_label="claude",
                        now=fixed_now,
                        device_slug="priv",
                    ),
                    f"Expected suppression for: {sensitive_summary!r}",
                )

            self.assertFalse((vault / "stream").exists())

            # 3) Normal public turn with a secret token and newlines/backticks in reason -> writes single-line trace with secret redacted.
            written = record_stop_event(
                cfg,
                NormalizedStopEvent(
                    session_id="s9`\n",
                    reason="end\n`turn`",
                    summary="Discussed private method refactoring with api_key=sk-1234567890abcdefghij12345",
                    edited_files=(str(pub_file),),
                ),
                adapter_label="claude",
                now=fixed_now,
                device_slug="priv",
            )
            self.assertIsNotNone(written)
            assert written is not None
            content = written.read_text(encoding="utf-8")
            bullet_lines = [line for line in content.splitlines() if line.startswith("- ")]
            self.assertEqual(len(bullet_lines), 1)
            self.assertIn("Discussed private method refactoring", bullet_lines[0])
            self.assertIn("[REDACTED]", bullet_lines[0])
            self.assertNotIn("sk-1234567890abcdefghij12345", content)
            self.assertNotIn("GIZLI-TEST-991", content)

    def test_session_start_open_tasks_summary_and_privacy(self) -> None:
        from metis.tasks import create_task

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'TaskContext'\n")
            _write(vault / "mind" / "memory.md", "# Memory\nCore fact.\n")
            cfg = load_config(vault, require_file=True)

            create_task(cfg, task_id="T-1", title="Ship v0.6.4 release", status="active")
            create_task(cfg, task_id="T-2", title="Wait on upstream review", status="waiting")
            create_task(cfg, task_id="T-3", title="Unblock CI runner", status="blocked")
            create_task(cfg, task_id="T-4", title="Completed cleanup", status="done")
            create_task(cfg, task_id="T-5", title="Dropped idea", status="cancelled")
            create_task(
                cfg,
                task_id="T-PRIV-1",
                title="SecretPrivateTaskTitle999",
                status="active",
                visibility="private",
            )

            ctx = build_session_context(cfg, max_tokens=1500)
            self.assertIn("0 inbox note(s), 0 proposal(s) awaiting approval, 3 open task(s)", ctx)
            self.assertIn("## Open Tasks", ctx)
            self.assertIn("- [T-1] (active) Ship v0.6.4 release", ctx)
            self.assertIn("- [T-3] (blocked) Unblock CI runner", ctx)
            self.assertIn("- [T-2] (waiting) Wait on upstream review", ctx)
            # Closed tasks and private tasks must never appear in SessionStart.
            self.assertNotIn("T-4", ctx)
            self.assertNotIn("T-5", ctx)
            self.assertNotIn("T-PRIV-1", ctx)
            self.assertNotIn("SecretPrivateTaskTitle999", ctx)

            # Tight token budget stays bounded without crashing.
            tiny_ctx = build_session_context(cfg, max_tokens=70)
            self.assertIn("3 open task(s)", tiny_ctx)
            self.assertLessEqual(estimate_tokens(tiny_ctx), 75)

            # Overflow (> 8 open tasks) stays capped with concise overflow indicator.
            for idx in range(10, 17):
                create_task(cfg, task_id=f"T-{idx}", title=f"Extra task {idx}", status="active")
            overflow_ctx = build_session_context(cfg, max_tokens=2000)
            self.assertIn("10 open task(s)", overflow_ctx)
            self.assertIn("... and 2 more open task(s)", overflow_ctx)

            # `metis config` exposes `[hooks].stream_trace`.
            cfg_out = io.StringIO()
            with redirect_stdout(cfg_out):
                rc_cfg = cli_main(["config", "--vault", str(vault)])
            self.assertEqual(rc_cfg, 0)
            cfg_json = json.loads(cfg_out.getvalue())
            self.assertEqual(
                cfg_json["hooks"],
                {"stream_trace": False, "require_checkpoint_on_edit": True},
            )

    def test_session_start_latest_checkpoint_safety_net_privacy_and_budget(self) -> None:
        from metis.checkpoints import record_checkpoint
        from metis.hooks import UNTRUSTED_CONTEXT_LABEL

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'CheckpointSafetyNet'\n")
            _write(vault / "02-projects" / "app.md", "# App\nPublic doc.\n")
            _write(vault / "02-projects" / "later-private.md", "# Later Private\nPublic at first.\n")
            _write(vault / "private" / "secret.md", "# Secret\nPrivateSecret888\n")
            cfg = load_config(vault, require_file=True)

            # 1) Missing checkpoints.jsonl -> omits ## Latest Checkpoint and creates nothing.
            ctx_empty = build_session_context(cfg, max_tokens=1500)
            self.assertNotIn("## Latest Checkpoint", ctx_empty)
            self.assertFalse((vault / "stream").exists())

            # 2) Public checkpoint with mixed refs -> injects compact block inside untrusted envelope without private refs.
            t1 = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
            record_checkpoint(
                cfg,
                harness="antigravity",
                event_id="evt-pub-1",
                summary="Completed public API migration cleanly.",
                refs=["02-projects/app.md", "private/secret.md"],
                now=t1,
            )
            ctx1 = build_session_context(cfg, max_tokens=1500)
            self.assertIn(UNTRUSTED_CONTEXT_LABEL, ctx1)
            self.assertIn("## Latest Checkpoint", ctx1)
            self.assertIn("[2026-12-10 10:00 UTC | antigravity | evt-pub-1]", ctx1)
            self.assertIn("Completed public API migration cleanly.", ctx1)
            self.assertIn("- Refs: 02-projects/app.md", ctx1)
            self.assertNotIn("private/secret.md", ctx1)
            self.assertNotIn("PrivateSecret888", ctx1)

            # 3) Newer checkpoint whose ONLY ref is private (or later privatized) must be skipped, falling back to evt-pub-1.
            t2 = datetime(2026, 12, 10, 11, 0, tzinfo=timezone.utc)
            record_checkpoint(
                cfg,
                harness="claude",
                event_id="evt-priv-only",
                summary="Sensitive private milestone MUST_NOT_INJECT_1",
                refs=["private/secret.md"],
                now=t2,
            )
            t3 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
            record_checkpoint(
                cfg,
                harness="claude",
                event_id="evt-became-priv",
                summary="Milestone on note later marked private MUST_NOT_INJECT_2",
                refs=["02-projects/later-private.md"],
                now=t3,
            )
            _write(
                vault / "02-projects" / "later-private.md",
                "---\nvisibility: private\n---\n# Now Private\n",
            )
            # Also append raw tampered JSONL lines with off-the-record and raw secret / private harness/event_id.
            cp_file = vault / "stream" / "checkpoints.jsonl"
            with cp_file.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "event_id": "evt-tampered-priv",
                            "timestamp": "2026-12-10T13:00:00+00:00",
                            "harness": "manual",
                            "session": "",
                            "summary": "Kept this turn off the record with sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
                            "refs": [],
                            "links": [],
                        }
                    )
                    + "\n"
                )
                fh.write(
                    json.dumps(
                        {
                            "event_id": "sk-proj-ZZZZZZZZZZZZZZZZZZZZZZZZ9999",
                            "timestamp": "2026-12-10T13:05:00+00:00",
                            "harness": "private/secret.md",
                            "session": "",
                            "summary": "Tampered metadata MUST_NOT_INJECT_3",
                            "refs": [],
                            "links": [],
                        }
                    )
                    + "\n"
                )

            ctx_fallback = build_session_context(cfg, max_tokens=1500)
            self.assertIn("## Latest Checkpoint", ctx_fallback)
            self.assertIn("evt-pub-1", ctx_fallback)
            self.assertIn("Completed public API migration cleanly.", ctx_fallback)
            for leaked in (
                "evt-priv-only",
                "MUST_NOT_INJECT_1",
                "evt-became-priv",
                "MUST_NOT_INJECT_2",
                "MUST_NOT_INJECT_3",
                "evt-tampered-priv",
                "later-private.md",
                "private/secret.md",
                "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
                "sk-proj-ZZZZZZZZZZZZZZZZZZZZZZZZ9999",
            ):
                self.assertNotIn(leaked, ctx_fallback)

            # 4) Long summary trims compactly and tight token budget stays strictly bounded.
            t4 = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
            long_summary = " ".join(f"word{i}" for i in range(120))
            record_checkpoint(
                cfg,
                harness="codex",
                event_id="evt-long",
                summary=long_summary,
                refs=["02-projects/app.md"],
                now=t4,
            )
            ctx_long = build_session_context(cfg, max_tokens=1500)
            cp_block = ctx_long.split("## Latest Checkpoint\n", 1)[1]
            self.assertLessEqual(len(cp_block.splitlines()), 2)
            self.assertIn("evt-long", cp_block)

            tiny_ctx = build_session_context(cfg, max_tokens=70)
            self.assertLessEqual(estimate_tokens(tiny_ctx), 75)

    def test_session_start_treats_empty_template_mind_files_as_empty_and_redistributes_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "BudgetVault"\n')

            long_rules = "# User Rules\n" + "\n".join(
                f"- Rule {i:02d}: keep outputs concise and strictly verified across platforms."
                for i in range(1, 25)
            )
            long_profile = "# User Profile\n" + "\n".join(
                f"- Trait {i:02d}: prefers grounded engineering trade-offs over filler."
                for i in range(1, 25)
            )
            _write(vault / "mind" / "rules.md", long_rules + "\n")
            _write(vault / "mind" / "profile.md", long_profile + "\n")

            # Baseline with memory/state/handoff absent on disk.
            cfg = load_config(vault, require_file=True)
            fixed_now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
            ctx_absent = build_session_context(cfg, max_tokens=260, now=fixed_now)

            # Create starter template files containing only headings + single/multi-line HTML comments.
            _write(
                vault / "mind" / "memory.md",
                "---\nupdated: 2026-12-10\n---\n"
                "# Long-Term Memory\n\n"
                "<!-- Distilled, token-bounded facts live here. -->\n\n"
                "## Core Facts\n"
                "<!--\nMulti-line placeholder comment.\n-->\n",
            )
            _write(
                vault / "mind" / "state.md",
                "# Active State <!-- inline comment -->\n\n### Pending\n",
            )
            _write(
                vault / "mind" / "handoff.md",
                "# Session Handoff\n\n<!-- One card per session -->\n",
            )

            ctx_templates = build_session_context(cfg, max_tokens=260, now=fixed_now)
            self.assertNotIn("## Long-Term Memory", ctx_templates)
            self.assertNotIn("## Active State", ctx_templates)
            self.assertNotIn("## Session Handoff", ctx_templates)
            # Identical budget distribution as when the empty template files do not exist at all.
            self.assertEqual(ctx_templates, ctx_absent)

            # Once real content is added to memory.md, it IS included and reduces rules' share under tight budget.
            _write(
                vault / "mind" / "memory.md",
                "# Long-Term Memory\n\n<!-- Distilled facts -->\n- Real durable fact: stdlib only.\n",
            )
            ctx_populated = build_session_context(cfg, max_tokens=260, now=fixed_now)
            self.assertIn("## Long-Term Memory", ctx_populated)
            self.assertIn("Real durable fact: stdlib only.", ctx_populated)
            rules_block_template = ctx_templates.split("## User Rules\n", 1)[1].split("\n\n## ", 1)[0]
            rules_block_populated = ctx_populated.split("## User Rules\n", 1)[1].split("\n\n## ", 1)[0]
            self.assertGreater(len(rules_block_template), len(rules_block_populated))

            # Non-heading content like `#obsidian-tag` or text beside an HTML comment is NOT stripped as empty.
            _write(vault / "mind" / "state.md", "# Active State\n<!-- note --> #focus-now\n")
            ctx_tag = build_session_context(cfg, max_tokens=600, now=fixed_now)
            self.assertIn("## Active State", ctx_tag)
            self.assertIn("#focus-now", ctx_tag)

            # Scoped rules file that leaves only comments/headings after project filtering is omitted cleanly.
            _write(
                vault / "mind" / "rules.md",
                "# User Rules\n<!-- template hint -->\n- [scope: other] Only for other project.\n",
            )
            ctx_filtered_empty = build_session_context(
                cfg, max_tokens=600, now=fixed_now, active_project="metis"
            )
            self.assertNotIn("## User Rules", ctx_filtered_empty)

    def test_session_start_sorts_handoff_cards_newest_first_regardless_of_file_order(self) -> None:
        from metis.handoff import HandoffCard
        from metis.hooks import _sort_handoff_cards_newest_first

        card_old = "## 2026-12-08 09:15 · codex · old00001\n- Oldest session work.\n"
        card_mid = "## 2026-12-09 14:30 · antigravity · mid00002\n- Middle session work.\n"
        card_new = "## 2026-12-10 18:45 · claude · new00003\n- Most recent session work.\n"
        card_bad_ts = "## 2026-99-99 99:99 · manual · bad00004\n- Unparseable date card.\n"

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "HandoffOrder"\n')
            cfg = load_config(vault, require_file=True)
            fixed_now = datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc)

            # 1) Prepended newest-at-top order in file: must keep newest first (not reverse it!).
            _write(
                vault / "mind" / "handoff.md",
                "# Session Handoff\n\n" + "\n".join([card_new, card_mid, card_old]),
            )
            ctx_top = build_session_context(cfg, max_tokens=800, now=fixed_now)
            self.assertLess(ctx_top.index("new00003"), ctx_top.index("mid00002"))
            self.assertLess(ctx_top.index("mid00002"), ctx_top.index("old00001"))

            # 2) Appended oldest-at-top order in file: must still put newest first.
            _write(
                vault / "mind" / "handoff.md",
                "# Session Handoff\n\n" + "\n".join([card_old, card_mid, card_new]),
            )
            ctx_bottom = build_session_context(cfg, max_tokens=800, now=fixed_now)
            self.assertLess(ctx_bottom.index("new00003"), ctx_bottom.index("mid00002"))
            self.assertLess(ctx_bottom.index("mid00002"), ctx_bottom.index("old00001"))

            # 3) Mixed/out-of-order + unparseable timestamp: dated newest->oldest, undated/invalid last.
            _write(
                vault / "mind" / "handoff.md",
                "# Session Handoff\n\n" + "\n".join([card_bad_ts, card_mid, card_new, card_old]),
            )
            ctx_mixed = build_session_context(cfg, max_tokens=800, now=fixed_now)
            self.assertLess(ctx_mixed.index("new00003"), ctx_mixed.index("mid00002"))
            self.assertLess(ctx_mixed.index("mid00002"), ctx_mixed.index("old00001"))
            self.assertLess(ctx_mixed.index("old00001"), ctx_mixed.index("bad00004"))

            # 4) Under a tight budget, newest card survives regardless of file order (top vs bottom).
            for label, cards_order in (
                ("top", [card_new, card_mid, card_old]),
                ("bottom", [card_old, card_mid, card_new]),
                ("middle", [card_old, card_new, card_mid]),
            ):
                _write(
                    vault / "mind" / "handoff.md",
                    "# Session Handoff\n\n" + "\n".join(cards_order),
                )
                tight = build_session_context(cfg, max_tokens=95, now=fixed_now)
                self.assertIn("new00003", tight, f"Newest card missing for order={label}")
                self.assertNotIn("old00001", tight, f"Oldest card leaked first for order={label}")

        # 5) Direct helper check with explicitly undated HandoffCard objects -> undated always last.
        undated_1 = HandoffCard(
            timestamp="",
            label="notes",
            session_id="und00001",
            heading="## Undated Notes · notes · und00001",
            body="- Keep last 1.",
            raw="## Undated Notes · notes · und00001\n- Keep last 1.",
        )
        dated_older = HandoffCard(
            timestamp="2026-12-09 08:00",
            label="codex",
            session_id="dat00001",
            heading="## 2026-12-09 08:00 · codex · dat00001",
            body="- Older.",
            raw="## 2026-12-09 08:00 · codex · dat00001\n- Older.",
        )
        dated_newer = HandoffCard(
            timestamp="2026-12-10 09:00",
            label="claude",
            session_id="dat00002",
            heading="## 2026-12-10 09:00 · claude · dat00002",
            body="- Newer.",
            raw="## 2026-12-10 09:00 · claude · dat00002\n- Newer.",
        )
        undated_2 = HandoffCard(
            timestamp="",
            label="extra",
            session_id="und00002",
            heading="## Another Undated",
            body="- Keep last 2.",
            raw="## Another Undated\n- Keep last 2.",
        )
        ordered = _sort_handoff_cards_newest_first([undated_1, dated_older, undated_2, dated_newer])
        self.assertEqual(
            [c.session_id for c in ordered],
            ["dat00002", "dat00001", "und00001", "und00002"],
        )

    def test_adapter_registry_rejects_removed_plain_and_unknown_adapters(self) -> None:
        self.assertEqual(HOOK_ADAPTERS, ("antigravity", "claude", "codex", "hermes"))
        self.assertEqual(HOOK_ADAPTERS, INSTALLABLE_ADAPTERS)
        self.assertNotIn("plain", HOOK_ADAPTERS)

        for bad_name in ("plain", "unknown"):
            with self.assertRaises(ValueError):
                get_adapter(bad_name)

        for hook_subcmd in ("stop", "session-start"):
            buf_err = io.StringIO()
            with redirect_stderr(buf_err):
                with self.assertRaises(SystemExit) as ctx:
                    cli_main(["hook", hook_subcmd, "--adapter", "plain"])
            self.assertNotEqual(ctx.exception.code, 0)

    def test_session_start_excludes_mind_archive_while_fts5_searches_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "ArchiveIsolationVault"\n')
            _write(vault / "mind" / "handoff.md", "# Handoff\n## 2026-12-10 10:00 · claude · active01\n- ActiveHandoffMarker\n")
            _write(vault / "mind" / "state.md", "# State\n- ActiveStateMarker\n")
            _write(vault / "mind" / "memory.md", "# Memory\n- ActiveMemoryMarker\n")

            archived_sentinels = {
                "mind/archive/handoff-2026-11.md": "ArchivedHandoffSentinel111",
                "mind/archive/state-2026-11.md": "ArchivedStateSentinel222",
                "mind/archive/memory-2026-11.md": "ArchivedMemorySentinel333",
                "mind/archive/decisions-2026-11.md": "ArchivedDecisionsSentinel444",
                "mind/archive/stream/2026-10-05-dev.md": "ArchivedStreamSentinel555",
            }
            for rel_path, token in archived_sentinels.items():
                _write(vault / rel_path, f"# Archive\n- {token}\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)

                ctx = build_session_context(cfg, max_tokens=2000)
                self.assertIn("ActiveHandoffMarker", ctx)
                self.assertIn("ActiveStateMarker", ctx)
                self.assertIn("ActiveMemoryMarker", ctx)
                for token in archived_sentinels.values():
                    self.assertNotIn(token, ctx)

                hook_out = handle_session_start({"cwd": str(vault)}, adapter="claude")
                hook_ctx = hook_out["hookSpecificOutput"]["additionalContext"]
                for token in archived_sentinels.values():
                    self.assertNotIn(token, hook_ctx)

                # Monthly compaction archives remain fully searchable via SQLite FTS5.
                for rel_path, token in archived_sentinels.items():
                    res = search_vault(cfg, token)
                    self.assertIn(rel_path, [hit.path for hit in res.hits])

    def test_antigravity_stop_contract_and_non_blockable_termination_reasons(self) -> None:
        agy = AntigravityAdapter()
        self.assertEqual(
            agy.format_stop_block("record checkpoint"),
            {"decision": "continue", "reason": "record checkpoint"},
        )
        self.assertNotIn("injectSteps", agy.format_stop_block("record checkpoint"))
        self.assertEqual(agy.format_stop_block("   "), {})

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "AgyStopVault"\n')
            note_path = vault / "wiki" / "note.md"
            _write(note_path, "# Note\nEdited content.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                base_time = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

                # Non-normal terminationReasons must never force continuation.
                for idx, term_reason in enumerate(
                    (
                        "USER_CANCELED",
                        "ERROR",
                        "MAX_INVOCATIONS",
                        "MAX_FORCED_INVOCATIONS",
                        "MAX_TOKEN_BUDGET_EXCEEDED",
                    )
                ):
                    sid = f"agy-nonblock-{idx}"
                    t_start = base_time + timedelta(minutes=idx)
                    t_edit = t_start + timedelta(seconds=5)
                    handle_session_start(
                        {"cwd": str(vault), "conversationId": sid},
                        adapter="antigravity",
                        now=t_start,
                    )
                    os.utime(note_path, (t_edit.timestamp(), t_edit.timestamp()))
                    out = handle_stop(
                        {
                            "cwd": str(vault),
                            "conversationId": sid,
                            "terminationReason": term_reason,
                        },
                        adapter="antigravity",
                        now=t_edit,
                    )
                    self.assertEqual(out, {}, msg=f"Expected no stop block for {term_reason}")

                # Normal terminations ("" and "NO_TOOL_CALL") block once per uncheckpointed edit batch,
                # and never block when continuationActive is true.
                for idx, term_reason in enumerate(("", "NO_TOOL_CALL")):
                    sid = f"agy-normal-{idx}"
                    t_start = base_time + timedelta(hours=1, minutes=idx)
                    t_edit = t_start + timedelta(seconds=5)
                    handle_session_start(
                        {"cwd": str(vault), "conversationId": sid},
                        adapter="antigravity",
                        now=t_start,
                    )
                    os.utime(note_path, (t_edit.timestamp(), t_edit.timestamp()))

                    blocked = handle_stop(
                        {
                            "cwd": str(vault),
                            "conversationId": sid,
                            "terminationReason": term_reason,
                        },
                        adapter="antigravity",
                        now=t_edit,
                    )
                    self.assertEqual(blocked.get("decision"), "continue")
                    self.assertEqual(set(blocked.keys()), {"decision", "reason"})
                    self.assertNotIn("injectSteps", blocked)
                    self.assertIn("--harness antigravity", blocked["reason"])

                    # Second stop in the same batch is suppressed by fingerprint guard.
                    self.assertEqual(
                        handle_stop(
                            {
                                "cwd": str(vault),
                                "conversationId": sid,
                                "terminationReason": term_reason,
                            },
                            adapter="antigravity",
                            now=t_edit,
                        ),
                        {},
                    )

                    # continuationActive: true never blocks even on a fresh edit.
                    t_edit2 = t_edit + timedelta(seconds=5)
                    os.utime(note_path, (t_edit2.timestamp(), t_edit2.timestamp()))
                    self.assertEqual(
                        handle_stop(
                            {
                                "cwd": str(vault),
                                "conversationId": sid,
                                "terminationReason": term_reason,
                                "continuationActive": True,
                            },
                            adapter="antigravity",
                            now=t_edit2,
                        ),
                        {},
                    )

    def test_antigravity_pre_invocation_zero_based_and_omitted_invocation_num(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "AgyPreVault"\n')
            _write(vault / "wiki" / "topic.md", "# Topic\nZeroBasedToken77\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                out_zero = handle_pre_invocation(
                    {
                        "cwd": str(vault),
                        "lastUserInput": "ZeroBasedToken77",
                        "invocationNum": 0,
                    },
                    adapter="antigravity",
                )
                self.assertIn("injectSteps", out_zero)

                out_one = handle_pre_invocation(
                    {
                        "cwd": str(vault),
                        "lastUserInput": "ZeroBasedToken77",
                        "invocationNum": 1,
                    },
                    adapter="antigravity",
                )
                self.assertEqual(out_one, {})

                out_omitted = handle_pre_invocation(
                    {
                        "cwd": str(vault),
                        "lastUserInput": "ZeroBasedToken77",
                    },
                    adapter="antigravity",
                )
                self.assertIn("injectSteps", out_omitted)


if __name__ == "__main__":
    unittest.main()
