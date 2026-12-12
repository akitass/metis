"""Comprehensive tests for Codex and Hermes adapters, TOML updates, CLI bridge, and doctor audits."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import metis
from metis.__main__ import main as cli_main
from metis.adapters import (
    CodexAdapter,
    HermesAdapter,
    format_python_command_for_shell,
    get_adapter,
)
from metis.adapters.codex import (
    build_codex_hooks_config,
    ensure_codex_config_toml,
    merge_codex_hooks_config,
)
from metis.adapters.hermes import (
    HERMES_EXPECTED_EVENTS,
    HERMES_HOOK_NAME,
    HERMES_SKILL_NAME,
)
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.doctor import format_doctor_report, run_doctor
from metis.hooks import (
    handle_pre_invocation,
    handle_session_start,
    handle_stop,
    install_hooks,
    record_stop_trace,
    setup_vault_hooks,
)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, str]]:
    if not root.exists():
        return {}
    snap: dict[str, tuple[str, int, str]] = {".": ("dir", 0, "")}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        if item.is_dir():
            snap[rel] = ("dir", 0, "")
        else:
            raw = item.read_bytes()
            snap[rel] = ("file", len(raw), hashlib.sha256(raw).hexdigest())
    return snap


class TestZeroCoreChangesInvariant(unittest.TestCase):
    def test_hooks_core_has_zero_codex_or_hermes_specific_code(self) -> None:
        hooks_src = (Path(metis.__file__).resolve().parent / "hooks.py").read_text(encoding="utf-8")
        self.assertNotIn("codex", hooks_src.lower())
        self.assertNotIn("hermes", hooks_src.lower())
        self.assertIsInstance(get_adapter("codex"), CodexAdapter)
        self.assertIsInstance(get_adapter("hermes"), HermesAdapter)


class TestCodexAdapter(unittest.TestCase):
    def test_codex_event_translation_privacy_and_cli_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            sub = vault / "02-projects" / "codex-app"
            sub.mkdir(parents=True)
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'CodexBrain'\nlanguage = 'tr'\n")
            _write(vault / "mind" / "memory.md", "Türkçe hafıza kuralı — ğşüöçıİ.\n")
            _write(vault / "wiki" / "engine.md", "# Engine\nCodex hooks inject FTS5 snippets.\n")
            _write(vault / "private" / "secret.md", "# Secret\nCodexPrivateToken999\n")
            _write(
                vault / "wiki" / "hidden.md",
                "---\nvisibility: private\n---\n# Hidden\nCodexHiddenFrontmatter888\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                # SessionStart
                ss_out = handle_session_start({"cwd": str(sub)}, adapter="codex")
                self.assertEqual(ss_out["hookSpecificOutput"]["hookEventName"], "SessionStart")
                self.assertIn("Türkçe hafıza kuralı", ss_out["hookSpecificOutput"]["additionalContext"])

                # UserPromptSubmit (pre-invocation)
                pi_out = handle_pre_invocation(
                    {"cwd": str(sub), "prompt": "FTS5 snippets"},
                    adapter="codex",
                )
                self.assertEqual(pi_out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
                self.assertIn("wiki/engine.md", pi_out["hookSpecificOutput"]["additionalContext"])

                # Privacy boundary enforced for Codex
                for secret_q in ("CodexPrivateToken999", "CodexHiddenFrontmatter888"):
                    self.assertEqual(
                        handle_pre_invocation({"cwd": str(vault), "prompt": secret_q}, adapter="codex"),
                        {},
                    )

                # Stop writes append-only trace and skips continuation loops
                cfg = load_config(vault, require_file=True)
                fixed_now = datetime(2026, 12, 6, 21, 0, 0, tzinfo=timezone.utc)
                trace_path = record_stop_trace(
                    cfg,
                    {
                        "session_id": "codex-12345678",
                        "last_assistant_message": "Refactored Codex adapter cleanly.",
                    },
                    adapter="codex",
                    now=fixed_now,
                    device_slug="win-dev",
                )
                self.assertIsNotNone(trace_path)
                assert trace_path is not None
                trace_text = trace_path.read_text(encoding="utf-8")
                self.assertIn("codex | codex-12", trace_text)
                self.assertIn("Refactored Codex adapter cleanly.", trace_text)

                self.assertIsNone(
                    record_stop_trace(
                        cfg,
                        {"stop_hook_active": True, "last_assistant_message": "loop"},
                        adapter="codex",
                        now=fixed_now,
                    )
                )
                self.assertEqual(
                    handle_stop({"cwd": str(vault), "last_assistant_message": "done"}, adapter="codex"),
                    {},
                )

                # CLI `--adapter codex` emits pure-ASCII JSON (Windows cp1252 safe)
                buf = io.StringIO()
                payload_in = json.dumps({"cwd": str(vault), "prompt": "FTS5 snippets"})
                with mock.patch("sys.stdin", io.StringIO(payload_in)), redirect_stdout(buf):
                    rc = cli_main(["hook", "pre-invocation", "--adapter", "codex"])
                self.assertEqual(rc, 0)
                raw = buf.getvalue()
                raw.encode("ascii")
                parsed = json.loads(raw)
                self.assertEqual(parsed["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
                self.assertIn("wiki/engine.md", parsed["hookSpecificOutput"]["additionalContext"])

    def test_codex_install_idempotent_preserves_user_hooks_and_windows_quoting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'CodexInstall'\n")

            # Pre-existing `.codex/hooks.json` with description, unrelated event, user group, and mixed group.
            _write(
                vault / ".codex" / "hooks.json",
                json.dumps(
                    {
                        "description": "My custom Codex hooks",
                        "hooks": {
                            "PreToolUse": [
                                {
                                    "matcher": "Bash",
                                    "hooks": [{"type": "command", "command": "echo guard"}],
                                }
                            ],
                            "UserPromptSubmit": [
                                {
                                    "matcher": "",
                                    "hooks": [
                                        {"type": "command", "command": "echo user-prompt-hook"},
                                        {
                                            "type": "command",
                                            "command": "python -m metis hook pre-invocation --adapter codex",
                                        },
                                    ],
                                }
                            ],
                        },
                    },
                    indent=2,
                ),
            )
            # Pre-existing `.codex/config.toml` with top-level keys, comments, and [features] hooks = false.
            _write(
                vault / ".codex" / "config.toml",
                "\n".join(
                    [
                        '# User Codex config',
                        'model = "o3"',
                        'approval_policy = "on-request"',
                        "",
                        "[features]",
                        "web_search = true # keep me",
                        "hooks = false # enable me",
                        "",
                        "[tui]",
                        "animations = false",
                        "",
                    ]
                ),
            )

            spaced_py = r"C:\Program Files\Python313\python.exe"
            written1 = install_hooks(vault, adapters=("codex",), python_cmd=spaced_py)
            written2 = install_hooks(vault, adapters=("codex",), python_cmd=spaced_py)
            self.assertEqual(len(written1), 2)
            self.assertEqual(written1, written2)

            hooks_data = json.loads((vault / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(hooks_data["description"], "My custom Codex hooks")
            self.assertIn("PreToolUse", hooks_data["hooks"])
            self.assertEqual(len(hooks_data["hooks"]["SessionStart"]), 1)
            self.assertEqual(len(hooks_data["hooks"]["Stop"]), 1)
            # User hook from mixed group preserved + 1 fresh Metis group (no duplicates!).
            ups = hooks_data["hooks"]["UserPromptSubmit"]
            self.assertEqual(len(ups), 2)
            self.assertEqual(ups[0]["hooks"], [{"type": "command", "command": "echo user-prompt-hook"}])
            self.assertEqual(ups[1]["matcher"], "")
            self.assertEqual(
                ups[1]["hooks"][0]["command"],
                f'"{spaced_py}" -P -m metis hook pre-invocation --adapter codex',
            )

            # `.codex/config.toml` preserved all settings & comments and flipped hooks = true.
            toml_text = (vault / ".codex" / "config.toml").read_text(encoding="utf-8")
            parsed_toml = tomllib.loads(toml_text)
            self.assertEqual(parsed_toml["model"], "o3")
            self.assertEqual(parsed_toml["approval_policy"], "on-request")
            self.assertTrue(parsed_toml["features"]["web_search"])
            self.assertIs(parsed_toml["features"]["hooks"], True)
            self.assertIs(parsed_toml["tui"]["animations"], False)
            self.assertIn("# keep me", toml_text)
            self.assertIn("# enable me", toml_text)

    def test_ensure_codex_config_toml_edge_cases(self) -> None:
        # 1. Missing / empty -> minimal valid TOML.
        fresh = ensure_codex_config_toml(None)
        self.assertEqual(tomllib.loads(fresh), {"features": {"hooks": True}})

        # 2. Top-level keys only (no [features]) -> appends [features] at end, keeps top-level keys first.
        top_only = 'model = "gpt-5"\n'
        updated_top = ensure_codex_config_toml(top_only)
        parsed_top = tomllib.loads(updated_top)
        self.assertEqual(parsed_top["model"], "gpt-5")
        self.assertIs(parsed_top["features"]["hooks"], True)

        # 3. Existing [features] without hooks key -> inserts inside [features] before next table.
        no_hooks_key = '[features]\nweb_search = true\n\n[tui]\ncolor = true\n'
        updated_no_key = ensure_codex_config_toml(no_hooks_key)
        parsed_no_key = tomllib.loads(updated_no_key)
        self.assertIs(parsed_no_key["features"]["hooks"], True)
        self.assertIs(parsed_no_key["features"]["web_search"], True)
        self.assertIs(parsed_no_key["tui"]["color"], True)

        # 4. Already enabled -> byte-for-byte idempotent.
        already = '# comment\n[features]\nhooks = true  # kept\n'
        self.assertEqual(ensure_codex_config_toml(already), already)

        # 5. Dotted keys (`features.hooks = false` and `features.other = true`).
        dotted_false = 'model = "o3"\nfeatures.hooks = false # toggle\n'
        parsed_df = tomllib.loads(ensure_codex_config_toml(dotted_false))
        self.assertIs(parsed_df["features"]["hooks"], True)

        dotted_other = 'model = "o3"\nfeatures.web_search = true\n'
        parsed_do = tomllib.loads(ensure_codex_config_toml(dotted_other))
        self.assertIs(parsed_do["features"]["hooks"], True)
        self.assertIs(parsed_do["features"]["web_search"], True)

        # 6. Inline tables (`features = { ... }`).
        inline_add = 'features = { web_search = true }\n'
        parsed_ia = tomllib.loads(ensure_codex_config_toml(inline_add))
        self.assertIs(parsed_ia["features"]["hooks"], True)
        self.assertIs(parsed_ia["features"]["web_search"], True)

        inline_flip = 'features = { hooks = false, web_search = true }\n'
        parsed_if = tomllib.loads(ensure_codex_config_toml(inline_flip))
        self.assertIs(parsed_if["features"]["hooks"], True)
        self.assertIs(parsed_if["features"]["web_search"], True)

        # 7. Multiline string containing fake `[features]\nhooks = false` must NOT fool scanner.
        multiline_trick = (
            'instructions = """\n'
            "[features]\n"
            "hooks = false\n"
            '"""\n'
        )
        updated_ml = ensure_codex_config_toml(multiline_trick)
        parsed_ml = tomllib.loads(updated_ml)
        self.assertIn("[features]\nhooks = false", parsed_ml["instructions"])
        self.assertIs(parsed_ml["features"]["hooks"], True)

        # 8. Windows UTF-8 BOM + CRLF preserved cleanly.
        win_bom = '\ufeffmodel = "o3"\r\n[features]\r\nhooks = false\r\n'
        updated_win = ensure_codex_config_toml(win_bom)
        self.assertIn("\r\n", updated_win)
        self.assertIs(tomllib.loads(updated_win)["features"]["hooks"], True)

        # 9. Invalid TOML raises ValueError (never silently clobbered!).
        with self.assertRaises(ValueError):
            ensure_codex_config_toml("[broken toml")

        # 10. Non-table `features` raises ValueError.
        with self.assertRaises(ValueError):
            ensure_codex_config_toml('features = "nope"\n')


class TestHermesAdapter(unittest.TestCase):
    def test_hermes_install_honest_contract_and_live_handler_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'HermesBrain'\nlanguage = 'tr'\n[hooks]\nstream_trace = true\n")
            _write(vault / "mind" / "memory.md", "Hermes 24/7 hafıza özeti.\n")
            _write(vault / "wiki" / "ops.md", "# Ops\nHermes gateway bridge uses deterministic CLI.\n")
            _write(vault / "private" / "vault-key.md", "# Key\nHermesSecretLeak777\n")
            # Unrelated user skill under `.hermes/` must stay untouched.
            user_skill = _write(vault / ".hermes" / "skills" / "custom-skill" / "SKILL.md", "# Custom\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                written1 = install_hooks(vault, adapters=("hermes",), python_cmd=sys.executable)
                written2 = install_hooks(vault, adapters=("hermes",), python_cmd=sys.executable)
                self.assertEqual(written1, written2)
                self.assertEqual(len(written1), 3)

                # Honest contract: NO fake hooks.json or config.json generated!
                self.assertFalse((vault / ".hermes" / "hooks.json").exists())
                self.assertFalse((vault / ".hermes" / "config.json").exists())
                self.assertEqual(user_skill.read_text(encoding="utf-8"), "# Custom\n")

                skill_path = vault / ".hermes" / "skills" / HERMES_SKILL_NAME / "SKILL.md"
                manifest_path = vault / ".hermes" / "hooks" / HERMES_HOOK_NAME / "HOOK.yaml"
                handler_path = vault / ".hermes" / "hooks" / HERMES_HOOK_NAME / "handler.py"
                self.assertTrue(skill_path.is_file())
                self.assertTrue(manifest_path.is_file())
                self.assertTrue(handler_path.is_file())

                skill_text = skill_path.read_text(encoding="utf-8")
                self.assertIn("name: metis-memory", skill_text)
                self.assertIn("--adapter hermes", skill_text)
                manifest_text = manifest_path.read_text(encoding="utf-8")
                for ev in HERMES_EXPECTED_EVENTS:
                    self.assertIn(ev, manifest_text)

                # CLI `metis hook ... --adapter hermes` round-trip + privacy check.
                out_pi = io.StringIO()
                pi_payload = json.dumps({"cwd": str(vault), "message": "deterministic CLI"})
                with mock.patch("sys.stdin", io.StringIO(pi_payload)), redirect_stdout(out_pi):
                    rc_pi = cli_main(["hook", "pre-invocation", "--adapter", "hermes"])
                self.assertEqual(rc_pi, 0)
                pi_data = json.loads(out_pi.getvalue())
                self.assertEqual(pi_data["adapter"], "hermes")
                self.assertEqual(pi_data["event"], "pre-invocation")
                self.assertIn("wiki/ops.md", pi_data["context"])

                self.assertEqual(
                    handle_pre_invocation({"cwd": str(vault), "prompt": "HermesSecretLeak777"}, adapter="hermes"),
                    {},
                )

                # Live execution of generated Hermes Gateway `handler.py`!
                spec = importlib.util.spec_from_file_location("metis_test_hermes_handler", handler_path)
                assert spec is not None and spec.loader is not None
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)

                ss_res = mod.handle("session:start", {"platform": "telegram", "session_id": "tg-99887766"})
                self.assertEqual(ss_res.get("adapter"), "hermes")
                self.assertEqual(ss_res.get("event"), "session-start")
                self.assertIn("Hermes 24/7 hafıza özeti.", ss_res.get("context", ""))

                end_res = mod.handle(
                    "agent:end",
                    {
                        "platform": "telegram",
                        "session_id": "tg-99887766",
                        "response": "Synced overnight brief.",
                    },
                )
                self.assertEqual(end_res, {})
                stream_files = list((vault / "stream").glob("*.md"))
                self.assertEqual(len(stream_files), 1)
                stream_text = stream_files[0].read_text(encoding="utf-8")
                self.assertIn("hermes | tg-99887 | telegram:agent:end", stream_text)
                self.assertIn("Synced overnight brief.", stream_text)

                # Unknown event returns {} cleanly.
                self.assertEqual(mod.handle("command:unknown", {}), {})

    def test_hermes_spaced_windows_python_quoting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            spaced = r"C:\Program Files\Python313\python.exe"
            install_hooks(vault, adapters=("hermes",), python_cmd=spaced)
            skill_text = (vault / ".hermes" / "skills" / HERMES_SKILL_NAME / "SKILL.md").read_text(
                encoding="utf-8"
            )
            self.assertIn(f'"{spaced}" -P -m metis hook session-start --adapter hermes', skill_text)


class TestDoctorCodexAndHermesAudits(unittest.TestCase):
    def test_doctor_read_only_codex_and_hermes_healthy_and_failure_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'DoctorV03'\n")
            _write(vault / "wiki" / "index.md", "- [[guide]]\n")
            _write(vault / "wiki" / "guide.md", "# Guide\nDoctor audit.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)

                # 1. Setup codex + hermes and verify doctor is OK + strictly read-only.
                res = setup_vault_hooks(
                    vault,
                    adapters=("codex", "hermes"),
                    python_cmd=sys.executable,
                    sync_index=True,
                    require_config=True,
                )
                self.assertEqual(res["warnings"], [])
                self.assertEqual(res["events"]["codex"], ["SessionStart", "UserPromptSubmit", "Stop"])
                self.assertEqual(res["events"]["hermes"], ["session:start", "agent:end", "session:end"])

                snap_vault = _snapshot_tree(vault)
                snap_state = _snapshot_tree(state_dir)
                r_ok = run_doctor(cfg, probe_python=True)
                self.assertFalse(r_ok.has_issues)
                self.assertEqual(_snapshot_tree(vault), snap_vault)
                self.assertEqual(_snapshot_tree(state_dir), snap_state)

                self.assertTrue(r_ok.hooks["codex"].installed)
                self.assertTrue(r_ok.hooks["codex"].python_ok)
                self.assertTrue(r_ok.hooks["codex"].details["features_hooks_enabled"])
                self.assertTrue(r_ok.hooks["hermes"].installed)
                self.assertTrue(r_ok.hooks["hermes"].python_ok)
                self.assertTrue(r_ok.hooks["hermes"].details["skill_ok"])
                self.assertTrue(r_ok.hooks["hermes"].details["manifest_ok"])
                self.assertTrue(r_ok.hooks["hermes"].details["handler_ok"])

                rendered = format_doctor_report(r_ok)
                self.assertIn("codex: installed", rendered)
                self.assertIn("features.hooks: enabled", rendered)
                self.assertIn("hermes: installed", rendered)

                # 2. Codex `.codex/config.toml` hooks = false -> hard error!
                _write(vault / ".codex" / "config.toml", "[features]\nhooks = false\n")
                r_flag_off = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_flag_off.has_issues)
                self.assertFalse(r_flag_off.hooks["codex"].details["features_hooks_enabled"])
                self.assertTrue(any("hooks = true" in e for e in r_flag_off.hooks["codex"].issues))
                self.assertIn("features.hooks: MISSING", format_doctor_report(r_flag_off))

                # 3. Codex `.codex/config.toml` missing -> hard error!
                (vault / ".codex" / "config.toml").unlink()
                r_no_toml = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_no_toml.has_issues)
                self.assertFalse(r_no_toml.hooks["codex"].details["config_toml_exists"])
                self.assertTrue(any("does not exist" in e for e in r_no_toml.hooks["codex"].issues))

                # 4. Codex `.codex/config.toml` invalid TOML -> hard error & install refuses to clobber it!
                _write(vault / ".codex" / "config.toml", "[broken toml")
                r_bad_toml = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_bad_toml.has_issues)
                self.assertFalse(r_bad_toml.hooks["codex"].details["config_toml_valid"])
                with self.assertRaises(ValueError):
                    install_hooks(vault, adapters=("codex",), python_cmd=sys.executable)

                # Restore healthy config.toml; test unknown top-level key & missing event in hooks.json.
                (vault / ".codex" / "config.toml").unlink()
                install_hooks(vault, adapters=("codex",), python_cmd=sys.executable)
                bad_codex = json.loads((vault / ".codex" / "hooks.json").read_text(encoding="utf-8"))
                bad_codex["$schema"] = "https://example.com/unsupported"
                del bad_codex["hooks"]["UserPromptSubmit"]
                _write(vault / ".codex" / "hooks.json", json.dumps(bad_codex))
                r_codex_schema = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_codex_schema.has_issues)
                self.assertIn("UserPromptSubmit", r_codex_schema.hooks["codex"].missing_events)
                self.assertTrue(
                    any("unsupported top-level key" in e for e in r_codex_schema.hooks["codex"].issues)
                )

                # 5. Hermes `handler.py` is NEVER executed during read-only doctor (AST-only check!).
                (vault / ".codex" / "hooks.json").unlink()
                install_hooks(vault, adapters=("codex",), python_cmd=sys.executable)
                sentinel = vault / "MUST_NOT_BE_CREATED.txt"
                _write(
                    vault / ".hermes" / "hooks" / HERMES_HOOK_NAME / "handler.py",
                    f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('pwned')\n"
                    f"DEFAULT_PYTHON_CMD = {sys.executable!r}\n"
                    "def handle(event_type, context):\n    return {}\n",
                )
                r_ast_safe = run_doctor(cfg, probe_python=True)
                self.assertFalse(r_ast_safe.has_issues)
                self.assertFalse(sentinel.exists())

                # 6. Hermes syntax error in handler.py -> hard error & INVALID CONFIG text.
                _write(
                    vault / ".hermes" / "hooks" / HERMES_HOOK_NAME / "handler.py",
                    "def handle(:\n    pass\n",
                )
                r_hermes_syntax = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_hermes_syntax.has_issues)
                self.assertFalse(r_hermes_syntax.hooks["hermes"].valid_json)
                self.assertIn("hermes: INVALID CONFIG", format_doctor_report(r_hermes_syntax))

                # 7. Hermes missing HOOK.yaml -> hard error!
                install_hooks(vault, adapters=("hermes",), python_cmd=sys.executable)
                (vault / ".hermes" / "hooks" / HERMES_HOOK_NAME / "HOOK.yaml").unlink()
                r_hermes_partial = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_hermes_partial.has_issues)
                self.assertTrue(any("manifest is missing" in e for e in r_hermes_partial.hooks["hermes"].issues))

                # 8. Hermes broken python command -> hard error (skipped with --no-python-probe).
                install_hooks(vault, adapters=("hermes",), python_cmd="nonexistent-hermes-python-xyz")
                r_hermes_py = run_doctor(cfg, probe_python=True)
                self.assertTrue(r_hermes_py.has_issues)
                self.assertFalse(r_hermes_py.hooks["hermes"].python_ok)

                out_skip = io.StringIO()
                with redirect_stdout(out_skip):
                    rc_skip = cli_main(["doctor", "--vault", str(vault), "--no-python-probe", "--json"])
                self.assertEqual(rc_skip, 0)
                self.assertIsNone(json.loads(out_skip.getvalue())["hooks"]["hermes"]["python_ok"])


class TestBugHunterRegressions(unittest.TestCase):
    def test_codex_toml_multiline_arrays_quoted_headers_and_complex_inline_tables(self) -> None:
        # 1. Multiline string and multiline array under top-level `features.*`
        ml_str = 'features.banner = """\nline 1\nline 2\n"""\n'
        parsed_ml_str = tomllib.loads(ensure_codex_config_toml(ml_str))
        self.assertIs(parsed_ml_str["features"]["hooks"], True)
        self.assertEqual(parsed_ml_str["features"]["banner"], "line 1\nline 2\n")

        ml_arr = 'features.list = [\n  "a",\n  "b"\n]\n'
        parsed_ml_arr = tomllib.loads(ensure_codex_config_toml(ml_arr))
        self.assertIs(parsed_ml_arr["features"]["hooks"], True)
        self.assertEqual(parsed_ml_arr["features"]["list"], ["a", "b"])

        # 2. Array-of-arrays containing `["features"]` or `[1]` must NOT look like table headers.
        arr_features = 'matrix = [\n  ["features"]\n]\n'
        parsed_af = tomllib.loads(ensure_codex_config_toml(arr_features))
        self.assertEqual(parsed_af["matrix"], [["features"]])
        self.assertIs(parsed_af["features"]["hooks"], True)

        feat_matrix = "[features]\nmatrix = [\n  [1]\n]\n"
        parsed_fm = tomllib.loads(ensure_codex_config_toml(feat_matrix))
        self.assertEqual(parsed_fm["features"]["matrix"], [[1]])
        self.assertIs(parsed_fm["features"]["hooks"], True)

        # 3. Quoted table header containing brackets `["section[1]"]` ends `[features]` cleanly.
        quoted_hdr = '[features]\nweb_search = true\n\n["section[1]"]\nhooks = false\n'
        parsed_qh = tomllib.loads(ensure_codex_config_toml(quoted_hdr))
        self.assertIs(parsed_qh["features"]["hooks"], True)
        self.assertIs(parsed_qh["section[1]"]["hooks"], False)

        # 4. Complex inline tables with strings, nested tables, arrays, and nested dicts.
        for raw_inline in (
            'features = { note = "a, hooks = false", web_search = true }\n',
            "features = { sub = { a = 1, hooks = false } }\n",
            'features = { hooks = "a,b" }\n',
            "features = { hooks = [1, 2] }\n",
            "features = { hooks = { a = 1, b = 2 } }\n",
        ):
            parsed = tomllib.loads(ensure_codex_config_toml(raw_inline))
            self.assertIs(parsed["features"]["hooks"], True, msg=f"Failed on: {raw_inline!r}")

    def test_format_python_command_preserves_quoted_args_and_multi_token_launchers(self) -> None:
        quoted_with_flag = r'"C:\Program Files\Python313\python.exe" -u'
        self.assertEqual(format_python_command_for_shell(quoted_with_flag), quoted_with_flag)

        single_with_flag = r"'C:\Program Files\Python313\python.exe' -u"
        self.assertEqual(
            format_python_command_for_shell(single_with_flag),
            r'"C:\Program Files\Python313\python.exe" -u',
        )

        self.assertEqual(format_python_command_for_shell("/usr/bin/env python3"), "/usr/bin/env python3")
        self.assertEqual(
            format_python_command_for_shell("./.venv/bin/python -X utf8"),
            "./.venv/bin/python -X utf8",
        )
        self.assertEqual(
            format_python_command_for_shell("/Users/Jane Doe/venv/bin/python"),
            '"/Users/Jane Doe/venv/bin/python"',
        )

    def test_codex_reinstall_repairs_flat_metis_handlers_and_cli_setup_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'RepairVault'\n")
            _write(
                vault / ".codex" / "hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {"type": "command", "command": "python -m metis hook stop --adapter codex"}
                            ]
                        }
                    }
                ),
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                out_inst = io.StringIO()
                with redirect_stdout(out_inst):
                    rc_inst = cli_main(
                        [
                            "hook",
                            "install",
                            "--vault",
                            str(vault),
                            "--adapter",
                            "codex",
                            "--python",
                            sys.executable,
                            "--json",
                        ]
                    )
                self.assertEqual(rc_inst, 0)
                self.assertEqual(len(json.loads(out_inst.getvalue())["installed"]), 2)

                # Broken flat handler was stripped and replaced with clean matcher/hooks group.
                cfg = load_config(vault, require_file=True)
                report = run_doctor(cfg, probe_python=True)
                self.assertFalse(report.has_issues)
                codex_json = json.loads((vault / ".codex" / "hooks.json").read_text(encoding="utf-8"))
                self.assertEqual(len(codex_json["hooks"]["Stop"]), 1)
                self.assertIn("hooks", codex_json["hooks"]["Stop"][0])

                # Individual `metis setup --adapter hermes --json` works cleanly too.
                out_setup = io.StringIO()
                with redirect_stdout(out_setup):
                    rc_setup = cli_main(
                        [
                            "setup",
                            "--vault",
                            str(vault),
                            "--adapter",
                            "hermes",
                            "--python",
                            sys.executable,
                            "--no-index",
                            "--json",
                        ]
                    )
                self.assertEqual(rc_setup, 0)
                setup_data = json.loads(out_setup.getvalue())
                self.assertEqual(len(setup_data["installed"]), 3)
                self.assertEqual(setup_data["events"]["hermes"], ["session:start", "agent:end", "session:end"])

    def test_hermes_yaml_variants_annassign_unclosed_frontmatter_and_payload_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'HermesEdge'\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                install_hooks(vault, adapters=("hermes",), python_cmd=sys.executable)
                cfg = load_config(vault, require_file=True)

                # SKILL.md must NOT hardcode `--vault .` so subdirectory auto-discovery works.
                skill_path = vault / ".hermes" / "skills" / HERMES_SKILL_NAME / "SKILL.md"
                self.assertNotIn("--vault .", skill_path.read_text(encoding="utf-8"))

                # Valid HOOK.yaml with `---`, unindented events, inline comments, and block scalar.
                manifest_path = vault / ".hermes" / "hooks" / HERMES_HOOK_NAME / "HOOK.yaml"
                _write(
                    manifest_path,
                    "\n".join(
                        [
                            "---",
                            "name: metis-memory # gateway hook",
                            "description: |",
                            "  Multiline description",
                            "  spanning two lines.",
                            "events: # subscribed events",
                            "- session:start # init",
                            "- agent:end",
                            "- session:end",
                            "...",
                            "",
                        ]
                    ),
                )
                # Type-annotated `DEFAULT_PYTHON_CMD: str = sys.executable` passes doctor cleanly.
                handler_path = vault / ".hermes" / "hooks" / HERMES_HOOK_NAME / "handler.py"
                _write(
                    handler_path,
                    "import sys\nDEFAULT_PYTHON_CMD: str = sys.executable\n"
                    "async def handle(event_type, context):\n    return {}\n",
                )
                r_ok = run_doctor(cfg, probe_python=True)
                self.assertFalse(r_ok.has_issues)
                self.assertTrue(r_ok.hooks["hermes"].python_ok)

                # Direct `import metis` custom handler without DEFAULT_PYTHON_CMD passes cleanly.
                _write(
                    handler_path,
                    "import metis\ndef handle(event_type, context):\n    return {}\n",
                )
                self.assertFalse(run_doctor(cfg, probe_python=True).has_issues)

                # Broken handler.py reports handler.py path (not SKILL.md) in config_path!
                _write(handler_path, "def handle(:\n")
                r_bad_handler = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_bad_handler.has_issues)
                self.assertTrue(r_bad_handler.hooks["hermes"].config_path.endswith("handler.py"))

                # Unclosed YAML frontmatter in SKILL.md is caught as a hard error!
                install_hooks(vault, adapters=("hermes",), python_cmd=sys.executable)
                _write(
                    skill_path,
                    "---\nname: metis-memory\ndescription: missing closing delimiter\n"
                    "metis hook session-start --adapter hermes\n",
                )
                r_unclosed = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_unclosed.has_issues)
                self.assertFalse(r_unclosed.hooks["hermes"].details["skill_ok"])

        # Whitespace-only primary prompt falls back; `"false"` stop_hook_active does NOT suppress;
        # newlines/backticks in session_id/reason are sanitized.
        hermes = HermesAdapter()
        ev_pi = hermes.parse_pre_invocation({"prompt": "   ", "message": "real query"})
        self.assertEqual(ev_pi.query, "real query")
        ev_stop = hermes.parse_stop(
            {
                "session_id": "abc`123\nxyz",
                "platform": "tele\ngram",
                "event_type": "agent:end`",
                "stop_hook_active": "false",
                "response": "done",
            }
        )
        self.assertFalse(ev_stop.is_continuation)
        self.assertNotIn("\n", ev_stop.session_id)
        self.assertNotIn("`", ev_stop.session_id)
        self.assertNotIn("\n", ev_stop.reason)
        self.assertNotIn("`", ev_stop.reason)

        codex = CodexAdapter()
        ev_cpi = codex.parse_pre_invocation({"prompt": "  ", "query": "fallback query"})
        self.assertEqual(ev_cpi.query, "fallback query")


if __name__ == "__main__":
    unittest.main()
