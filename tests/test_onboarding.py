"""Unit tests for guided onboarding and vault bootstrap (`metis init`)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from metis.__main__ import main as cli_main
from metis.config import DEFAULT_PRE_INVOCATION_MAX_TOKENS, VaultPaths, load_config
from metis.hooks import ANTIGRAVITY_HOOK_KEY, build_session_context
from metis.lint import run_lint
from metis.onboarding import (
    VAULT_AGENTS_TEMPLATE_PATH,
    VAULT_CLAUDE_TEMPLATE_PATH,
    OnboardingAnswers,
    collect_interactive_answers,
    initialize_vault,
)


class TestOnboarding(unittest.TestCase):
    def test_bundled_vault_templates_exist(self) -> None:
        self.assertTrue(VAULT_AGENTS_TEMPLATE_PATH.is_file())
        self.assertTrue(VAULT_CLAUDE_TEMPLATE_PATH.is_file())
        self.assertEqual(
            VAULT_CLAUDE_TEMPLATE_PATH.read_text(encoding="utf-8"),
            "@AGENTS.md\n",
        )

    def test_clean_vault_bootstrap_passes_doctor_and_session_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "my-brain"
            answers = OnboardingAnswers(
                vault_name="DemoBrain",
                assistant_name="Atlas",
                language="tr",
                user_name="User",
                focus_areas=("software", "research"),
                communication_style="concise",
                adapters=("antigravity", "claude"),
                init_git=False,
            )

            res = initialize_vault(vault, answers)
            self.assertFalse(res.git_initialized)
            self.assertFalse((vault / ".git").exists())
            self.assertEqual(len(res.installed_hooks), 2)

            # Both Antigravity (3 events) and Claude Code (3 events) hook files are installed.
            agy = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(
                set(agy[ANTIGRAVITY_HOOK_KEY].keys()),
                {"SessionStart", "PreInvocation", "Stop"},
            )
            claude = json.loads((vault / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(
                set(claude["hooks"].keys()),
                {"SessionStart", "UserPromptSubmit", "Stop"},
            )

            # AGENTS.md has the full 5-section rules; CLAUDE.md points to @AGENTS.md.
            agents_text = (vault / "AGENTS.md").read_text(encoding="utf-8")
            claude_text = (vault / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertEqual(claude_text, "@AGENTS.md\n")
            self.assertIn("DemoBrain", agents_text)
            self.assertIn("## 1. Identity & Language", agents_text)
            self.assertIn("## 5. Untrusted Inputs", agents_text)
            self.assertIn("`mind/profile.md`", agents_text)
            self.assertIn("`01-inbox/`", agents_text)

            # Fresh vault passes 0-token lint with zero issues and zero pending items.
            cfg = load_config(vault, require_file=True)
            self.assertEqual(
                cfg.retrieval.pre_invocation_max_tokens,
                DEFAULT_PRE_INVOCATION_MAX_TOKENS,
            )
            report = run_lint(cfg)
            self.assertFalse(report.has_issues)
            self.assertFalse(report.has_pending)

            # SessionStart context picks up the seeded profile cleanly.
            ctx = build_session_context(cfg)
            self.assertIn("DemoBrain", ctx)
            self.assertIn("Atlas", ctx)
            self.assertIn("software, research", ctx)

    def test_non_destructive_rerun_preserves_existing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            answers = OnboardingAnswers(
                vault_name="Brain",
                assistant_name="Atlas",
                adapters=(),
            )
            initialize_vault(vault, answers)

            custom_profile = "# User Profile\nMy custom edits.\n"
            (vault / "mind" / "profile.md").write_text(custom_profile, encoding="utf-8")

            res2 = initialize_vault(vault, answers, force=False)
            self.assertIn("mind/profile.md", res2.skipped_files)
            self.assertEqual(
                (vault / "mind" / "profile.md").read_text(encoding="utf-8"),
                custom_profile,
            )

            res3 = initialize_vault(vault, answers, force=True)
            self.assertIn("mind/profile.md", res3.created_files)
            self.assertNotIn("My custom edits.", (vault / "mind" / "profile.md").read_text(encoding="utf-8"))

    def test_custom_paths_respected_without_hardcoding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            custom = VaultPaths(
                mind="core",
                stream="journal",
                wiki="kb",
                inbox="drop",
                projects="work",
                areas="life",
                archive="old",
                private="secret",
            )
            answers = OnboardingAnswers(
                vault_name="CustomVault",
                assistant_name="Nova",
                paths=custom,
                adapters=(),
            )
            initialize_vault(vault, answers)

            self.assertTrue((vault / "core" / "profile.md").is_file())
            self.assertTrue((vault / "kb" / "index.md").is_file())
            self.assertTrue((vault / "drop").is_dir())
            self.assertTrue((vault / "secret").is_dir())
            self.assertFalse((vault / "01-inbox").exists())

            agents_text = (vault / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("`secret/`", agents_text)
            self.assertIn("`kb/index.md`", agents_text)
            self.assertIn("`drop/`", agents_text)
            self.assertIn("`core/proposals.md`", agents_text)
            self.assertIn("`core/decisions.md`", agents_text)
            self.assertEqual((vault / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")
            # Bare init leaves profile.md empty for agent's first-run onboarding chat.
            self.assertEqual((vault / "core" / "profile.md").read_text(encoding="utf-8"), "")

    def test_optional_git_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "git-vault"
            answers = OnboardingAnswers(
                vault_name="GitBrain",
                adapters=(),
                init_git=True,
            )
            res = initialize_vault(vault, answers)
            self.assertTrue((vault / ".gitignore").is_file())
            # Git is installed in the test environment; verify .git was created cleanly.
            self.assertTrue(res.git_initialized)
            self.assertTrue((vault / ".git").is_dir())

    def test_interactive_onboarding_interview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "my-os"
            replies = iter(
                [
                    "PersonalOS",
                    "Echo",
                    "tr",
                    "Ada",
                    "engineering, design",
                    "direct and concise",
                    "all",
                    "evet",
                ]
            )
            printed: list[str] = []
            answers = collect_interactive_answers(
                vault,
                input_fn=lambda _prompt: next(replies),
                print_fn=printed.append,
            )
            self.assertEqual(answers.vault_name, "PersonalOS")
            self.assertEqual(answers.assistant_name, "Echo")
            self.assertEqual(answers.language, "tr")
            self.assertEqual(answers.user_name, "Ada")
            self.assertEqual(answers.focus_areas, ("engineering", "design"))
            self.assertEqual(answers.communication_style, "direct and concise")
            self.assertEqual(answers.adapters, ("antigravity", "claude"))
            self.assertTrue(answers.init_git)

    def test_cli_init_non_interactive_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "cli-vault"
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(
                    [
                        "init",
                        "--vault",
                        str(vault),
                        "--non-interactive",
                        "--name",
                        "CliBrain",
                        "--assistant",
                        "Atlas",
                        "--language",
                        "tr",
                        "--adapter",
                        "none",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["installed_hooks"], [])
            self.assertFalse(data["git_initialized"])
            self.assertTrue((vault / "config.toml").is_file())

    def test_cli_init_installs_three_event_hooks_for_all_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "cli-hooks-vault"
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(
                    [
                        "init",
                        "--vault",
                        str(vault),
                        "--non-interactive",
                        "--name",
                        "HookBrain",
                        "--adapter",
                        "all",
                        "--python",
                        "python3",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(
                data["installed_hooks"],
                [".agents/hooks.json", ".claude/settings.json"],
            )

            agy = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            agy_group = agy[ANTIGRAVITY_HOOK_KEY]
            self.assertEqual(
                set(agy_group.keys()),
                {"SessionStart", "PreInvocation", "Stop"},
            )
            self.assertEqual(
                agy_group["PreInvocation"][0]["command"],
                "python3 -m metis hook pre-invocation --adapter antigravity",
            )

            claude = json.loads((vault / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(
                set(claude["hooks"].keys()),
                {"SessionStart", "UserPromptSubmit", "Stop"},
            )
            self.assertEqual(
                claude["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"],
                "python3 -m metis hook pre-invocation --adapter claude",
            )


if __name__ == "__main__":
    unittest.main()
