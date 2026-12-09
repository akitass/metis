"""Unit tests for guided onboarding and vault bootstrap (`metis init`)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.compact import compact_vault
from metis.config import (
    DEFAULT_PRE_INVOCATION_MAX_TOKENS,
    STATE_DIR_ENV_VAR,
    VaultPaths,
    load_config,
)
from metis.doctor import run_doctor
from metis.hooks import ANTIGRAVITY_HOOK_KEY, build_session_context, handle_pre_invocation, handle_stop
from metis.lint import run_lint
from metis.maintain import run_maintain
from metis.onboarding import (
    VAULT_AGENTS_TEMPLATE_PATH,
    VAULT_CLAUDE_TEMPLATE_PATH,
    OnboardingAnswers,
    collect_interactive_answers,
    initialize_vault,
)
from metis.search import retrieve
from metis.writer import create_note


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

            # Lazy default: only core/ (+ mind starter files), config.toml, AGENTS.md, CLAUDE.md exist.
            self.assertTrue((vault / "core" / "profile.md").is_file())
            self.assertFalse((vault / "kb").exists())
            self.assertFalse((vault / "drop").exists())
            self.assertFalse((vault / "secret").exists())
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

            # Opt-in `--scaffold` creates all configured custom optional folders and wiki index.
            initialize_vault(vault, answers, scaffold=True)
            self.assertTrue((vault / "kb" / "index.md").is_file())
            self.assertTrue((vault / "drop").is_dir())
            self.assertTrue((vault / "secret").is_dir())
            self.assertFalse((vault / "01-inbox").exists())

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
            self.assertEqual(answers.adapters, ("antigravity", "claude", "codex", "hermes"))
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
                [
                    ".agents/hooks.json",
                    ".claude/settings.json",
                    ".codex/hooks.json",
                    ".codex/config.toml",
                    ".hermes/skills/metis-memory/SKILL.md",
                    ".hermes/hooks/metis-memory/HOOK.yaml",
                    ".hermes/hooks/metis-memory/handler.py",
                ],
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

            codex = json.loads((vault / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(
                set(codex["hooks"].keys()),
                {"SessionStart", "UserPromptSubmit", "Stop"},
            )
            self.assertEqual(
                codex["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"],
                "python3 -m metis hook pre-invocation --adapter codex",
            )
            self.assertIn("hooks = true", (vault / ".codex" / "config.toml").read_text(encoding="utf-8"))
            self.assertTrue((vault / ".hermes" / "skills" / "metis-memory" / "SKILL.md").is_file())
            self.assertTrue((vault / ".hermes" / "hooks" / "metis-memory" / "HOOK.yaml").is_file())
            self.assertTrue((vault / ".hermes" / "hooks" / "metis-memory" / "handler.py").is_file())
            # Hermes must never invent a fake hooks.json file.
            self.assertFalse((vault / ".hermes" / "hooks.json").exists())

    def test_cli_init_default_adapter_avoids_unused_client_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Default `metis init` (without --adapter) installs ONLY antigravity (no unused .claude/.codex/.hermes).
            default_vault = Path(tmp) / "default-vault"
            out_default = io.StringIO()
            with redirect_stdout(out_default):
                rc = cli_main(
                    [
                        "init",
                        "--vault",
                        str(default_vault),
                        "--non-interactive",
                        "--name",
                        "DefaultBrain",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            data_default = json.loads(out_default.getvalue())
            self.assertEqual(data_default["installed_hooks"], [".agents/hooks.json"])
            self.assertTrue((default_vault / ".agents" / "hooks.json").is_file())
            self.assertFalse((default_vault / ".claude").exists())
            self.assertFalse((default_vault / ".codex").exists())
            self.assertFalse((default_vault / ".hermes").exists())

            # Selecting `--adapter codex` creates ONLY `.codex/` and zero other client directories.
            codex_vault = Path(tmp) / "codex-only-vault"
            out_codex = io.StringIO()
            with redirect_stdout(out_codex):
                rc_codex = cli_main(
                    [
                        "init",
                        "--vault",
                        str(codex_vault),
                        "--non-interactive",
                        "--adapter",
                        "codex",
                        "--json",
                    ]
                )
            self.assertEqual(rc_codex, 0)
            data_codex = json.loads(out_codex.getvalue())
            self.assertEqual(
                data_codex["installed_hooks"],
                [".codex/hooks.json", ".codex/config.toml"],
            )
            self.assertFalse((codex_vault / ".agents").exists())
            self.assertFalse((codex_vault / ".claude").exists())
            self.assertFalse((codex_vault / ".hermes").exists())

            # Selecting `--adapter hermes` creates ONLY `.hermes/` and zero other client directories.
            hermes_vault = Path(tmp) / "hermes-only-vault"
            out_hermes = io.StringIO()
            with redirect_stdout(out_hermes):
                rc_hermes = cli_main(
                    [
                        "init",
                        "--vault",
                        str(hermes_vault),
                        "--non-interactive",
                        "--adapter",
                        "hermes",
                        "--json",
                    ]
                )
            self.assertEqual(rc_hermes, 0)
            data_hermes = json.loads(out_hermes.getvalue())
            self.assertEqual(
                data_hermes["installed_hooks"],
                [
                    ".hermes/skills/metis-memory/SKILL.md",
                    ".hermes/hooks/metis-memory/HOOK.yaml",
                    ".hermes/hooks/metis-memory/handler.py",
                ],
            )
            self.assertFalse((hermes_vault / ".agents").exists())
            self.assertFalse((hermes_vault / ".claude").exists())
            self.assertFalse((hermes_vault / ".codex").exists())

            # Interactive interview supports selecting `codex, hermes` cleanly.
            replies = iter(["CustomOS", "Atlas", "en", "", "", "", "codex, hermes", "n"])
            answers = collect_interactive_answers(
                Path(tmp) / "interactive-vault",
                input_fn=lambda _prompt: next(replies),
                print_fn=lambda _msg: None,
            )
            self.assertEqual(answers.adapters, ("codex", "hermes"))

    def test_lazy_init_on_demand_creation_scaffold_and_tool_tolerance(self) -> None:
        optional_folders = (
            "01-inbox",
            "02-projects",
            "03-areas",
            "04-archive",
            "stream",
            "wiki",
            "tasks",
            "private",
        )
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            lazy_vault = Path(tmp) / "lazy-vault"

            with mock.patch.dict(
                os.environ,
                {STATE_DIR_ENV_VAR: str(state_dir), "METIS_DEVICE_ID": "laptop"},
            ):
                # 1) Default `metis init` creates ONLY core files + `mind/` (no empty optional dirs).
                out_init = io.StringIO()
                with redirect_stdout(out_init):
                    rc_init = cli_main(
                        [
                            "init",
                            "--vault",
                            str(lazy_vault),
                            "--non-interactive",
                            "--name",
                            "LazyBrain",
                            "--adapter",
                            "all",
                            "--json",
                        ]
                    )
                self.assertEqual(rc_init, 0)
                init_data = json.loads(out_init.getvalue())
                self.assertFalse(init_data["scaffold"])
                self.assertEqual(init_data["created_dirs"], ["mind"])
                self.assertTrue((lazy_vault / "config.toml").is_file())
                self.assertTrue((lazy_vault / "AGENTS.md").is_file())
                self.assertTrue((lazy_vault / "CLAUDE.md").is_file())
                self.assertTrue((lazy_vault / "mind").is_dir())
                for name in ("profile.md", "memory.md", "decisions.md", "state.md", "proposals.md"):
                    self.assertTrue((lazy_vault / "mind" / name).is_file())
                for folder in optional_folders:
                    self.assertFalse((lazy_vault / folder).exists(), f"Should not pre-create {folder}")

                # Numbered defaults remain preserved in config.toml.
                cfg = load_config(lazy_vault, require_file=True)
                self.assertEqual(cfg.paths.inbox, "01-inbox")
                self.assertEqual(cfg.paths.projects, "02-projects")
                self.assertEqual(cfg.paths.areas, "03-areas")
                self.assertEqual(cfg.paths.archive, "04-archive")

                # 2) doctor, lint, compact, search, maintain, and hooks tolerate missing optional dirs cleanly.
                lint_report = run_lint(cfg)
                self.assertFalse(lint_report.has_issues)
                self.assertFalse(lint_report.has_pending)

                compact_report = compact_vault(cfg, dry_run=False)
                self.assertEqual(compact_report.total_archived_entries, 0)
                self.assertEqual(compact_report.total_moved_streams, 0)
                self.assertFalse((lazy_vault / "04-archive").exists())

                search_idx = retrieve(cfg, mode="index")
                self.assertEqual(search_idx.total_matches, 0)
                search_fts = retrieve(cfg, "LazyBrain", mode="fts")
                self.assertGreaterEqual(search_fts.total_matches, 0)

                doc_report = run_doctor(cfg, probe_python=False)
                self.assertFalse(doc_report.has_issues, doc_report.errors)
                self.assertTrue(doc_report.to_dict()["ok"], doc_report.errors)
                self.assertEqual(doc_report.errors, ())
                self.assertEqual(doc_report.warnings, ())

                maint_report = run_maintain(cfg, probe_python=False)
                self.assertTrue(maint_report.ok, maint_report.to_dict())
                self.assertFalse(maint_report.doctor.has_issues)

                ctx = build_session_context(cfg)
                self.assertIn("LazyBrain", ctx)
                pre_out = handle_pre_invocation(
                    {"cwd": str(lazy_vault), "prompt": "LazyBrain"},
                    adapter="claude",
                )
                self.assertIsInstance(pre_out, dict)

                # Still zero empty optional folders created by read/maintenance/search/hooks.
                for folder in optional_folders:
                    self.assertFalse((lazy_vault / folder).exists())

                # 3) Default-off stream_trace keeps stream/ absent until opted in or a real write occurs.
                handle_stop(
                    {"cwd": str(lazy_vault), "session_id": "s0", "summary": "Should not write by default"},
                    adapter="claude",
                )
                self.assertFalse((lazy_vault / "stream").exists())

                cfg_text = cfg.config_path.read_text(encoding="utf-8")
                cfg.config_path.write_text(
                    cfg_text.replace("stream_trace = false", "stream_trace = true"),
                    encoding="utf-8",
                )
                handle_stop(
                    {"cwd": str(lazy_vault), "session_id": "s1", "summary": "First checkpoint"},
                    adapter="claude",
                )
                self.assertTrue((lazy_vault / "stream").is_dir())
                self.assertEqual(len(list((lazy_vault / "stream").glob("*-laptop.md"))), 1)

                create_note(cfg, "02-projects/alpha.md", "# Alpha\nProject note.\n")
                self.assertTrue((lazy_vault / "02-projects" / "alpha.md").is_file())

                create_note(cfg, "wiki/topic.md", "# Topic\nKnowledge note.\n")
                self.assertTrue((lazy_vault / "wiki" / "topic.md").is_file())

                # 4) `metis init --scaffold` creates all 8 folders + wiki/index.md up front.
                scaffold_vault = Path(tmp) / "scaffold-vault"
                out_scaf = io.StringIO()
                with redirect_stdout(out_scaf):
                    rc_scaf = cli_main(
                        [
                            "init",
                            "--vault",
                            str(scaffold_vault),
                            "--non-interactive",
                            "--name",
                            "ScaffoldBrain",
                            "--adapter",
                            "none",
                            "--scaffold",
                            "--json",
                        ]
                    )
                self.assertEqual(rc_scaf, 0)
                scaf_data = json.loads(out_scaf.getvalue())
                self.assertTrue(scaf_data["scaffold"])
                self.assertTrue((scaffold_vault / "mind").is_dir())
                self.assertTrue((scaffold_vault / "wiki" / "index.md").is_file())
                for folder in optional_folders:
                    self.assertTrue((scaffold_vault / folder).is_dir(), f"--scaffold should create {folder}")

                # 5) `--scaffold --dry-run` plans all dirs without writing a single byte.
                dry_vault = Path(tmp) / "dry-scaffold"
                res_dry = initialize_vault(
                    dry_vault,
                    OnboardingAnswers(vault_name="DryScaffold", adapters=()),
                    scaffold=True,
                    dry_run=True,
                )
                self.assertTrue(res_dry.scaffold)
                self.assertEqual(len(res_dry.created_dirs), 9)
                self.assertFalse(dry_vault.exists())

    def test_initialize_vault_degrades_gracefully_on_index_permission_error(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "sandbox-vault"
            with mock.patch(
                "metis.onboarding.index_vault",
                side_effect=PermissionError("sandbox denied state dir"),
            ):
                res = initialize_vault(
                    vault,
                    OnboardingAnswers(
                        vault_name="SandboxBrain",
                        adapters=("antigravity",),
                    ),
                )
            self.assertTrue((vault / "config.toml").is_file())
            self.assertTrue((vault / ".agents" / "hooks.json").is_file())
            self.assertTrue(
                any(
                    "SessionStart" in w and "metis index --vault" in w
                    for w in res.warnings
                ),
                res.warnings,
            )

    def test_vault_agents_template_enforces_direct_default_tone_and_no_coach_intro(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "tone-vault"
            initialize_vault(
                vault,
                OnboardingAnswers(vault_name="ToneBrain", adapters=()),
            )
            agents_text = (vault / "AGENTS.md").read_text(encoding="utf-8")
            line_count = len(agents_text.splitlines())
            self.assertGreaterEqual(line_count, 35)
            self.assertLessEqual(line_count, 42)
            lower = agents_text.lower()
            self.assertIn("direct, concise, and grounded", lower)
            self.assertIn("no forced warmth", lower)
            self.assertIn("sycophancy", lower)
            self.assertIn("cheerleading", lower)
            self.assertIn("coach/therapist fluff", lower)
            self.assertIn("up to 3 concrete things", lower)
            self.assertIn("how to address the user", lower)
            self.assertIn("current main focus", lower)
            self.assertIn("working/communication style", lower)
            self.assertIn("never re-interview once filled", lower)


if __name__ == "__main__":
    unittest.main()
