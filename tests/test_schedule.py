"""Unit tests for strictly read-only `metis schedule` template generator."""

from __future__ import annotations

import hashlib
import io
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import metis
from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.schedule import (
    VALID_SCHEDULE_FORMATS,
    generate_schedule_template,
    parse_schedule_time,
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


class TestScheduleReadOnlyGenerator(unittest.TestCase):
    def test_schedule_module_never_imports_subprocess_or_mutates_disk(self) -> None:
        src = (Path(metis.__file__).resolve().parent / "schedule.py").read_text(encoding="utf-8")
        self.assertNotIn("import subprocess", src)
        self.assertNotIn("os.system", src)
        self.assertNotIn(".write_text(", src)
        self.assertNotIn(".write_bytes(", src)

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "My Vault"
            state_dir = Path(tmp) / "My State"
            fake_home = Path(tmp) / "FakeHome"
            fake_home.mkdir()
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'My Brain'\n")

            snap_vault = _snapshot_tree(vault)
            snap_state = _snapshot_tree(state_dir)
            snap_home = _snapshot_tree(fake_home)

            with mock.patch.dict(
                os.environ,
                {
                    STATE_DIR_ENV_VAR: str(state_dir),
                    "HOME": str(fake_home),
                    "USERPROFILE": str(fake_home),
                },
            ):
                for fmt in VALID_SCHEDULE_FORMATS:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli_main(
                            [
                                "schedule",
                                "--format",
                                fmt,
                                "--time",
                                "04:15",
                                "--vault",
                                str(vault),
                                "--python",
                                r"C:\Program Files\Python313\python.exe",
                                "--strict",
                                "--json",
                            ]
                        )
                    self.assertEqual(rc, 0)
                    payload = json.loads(out.getvalue())
                    self.assertTrue(payload["read_only"])
                    self.assertEqual(payload["format"], fmt)
                    self.assertEqual(payload["time"], "04:15")
                    self.assertEqual(payload["cron_expression"], "15 4 * * *")

            # ZERO bytes written anywhere (vault, state dir, or home dir)!
            self.assertEqual(_snapshot_tree(vault), snap_vault)
            self.assertEqual(_snapshot_tree(state_dir), snap_state)
            self.assertEqual(_snapshot_tree(fake_home), snap_home)

    def test_hermes_first_class_template_uses_config_paths_and_write_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "Custom Vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[vault]",
                        "name = 'AtlasBrain'",
                        "[paths]",
                        "mind = 'core'",
                        "stream = 'journal'",
                        "wiki = 'kb'",
                        "inbox = 'drop'",
                        "private = 'secret'",
                        "[mind_files]",
                        "profile = 'me.md'",
                        "decisions = 'adr.md'",
                        "proposals = 'queue.md'",
                    ]
                ),
            )
            cfg = load_config(vault, require_file=True)
            sched = generate_schedule_template(
                cfg,
                fmt="hermes",
                time_str="02:30",
                python_cmd="python3",
            )
            self.assertEqual(sched.cron_expression, "30 2 * * *")
            self.assertIn("metis maintain --vault", sched.template)
            self.assertIn("--json", sched.template)
            self.assertIn("summary.distill_needed", sched.template)
            self.assertIn("metis distill prepare", sched.template)
            self.assertIn("metis distill propose", sched.template)
            self.assertIn("metis distill mark-done", sched.template)
            # Zero hardcoded paths: all custom config paths appear cleanly.
            for expected in (
                "`drop/`",
                "`journal/`",
                "`kb/`",
                "`core/me.md`",
                "`core/adr.md`",
                "`core/queue.md`",
                "`secret/`",
            ):
                self.assertIn(expected, sched.template)
            self.assertIn("NEVER edit `core/me.md` or `core/adr.md` directly", sched.template)
            self.assertIn("NEVER modifies ~/.hermes/", sched.template)

    def test_windows_schtasks_cron_and_launchd_valid_syntax_and_quoting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "Vault With Spaces & 100%"
            state_dir = Path(tmp) / "State With Spaces"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'R&D <Brain>'\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                spaced_py = r"C:\Program Files\Python313\python.exe"

                # 1. Windows `schtasks` double-quotes both spaced Python and spaced vault path.
                win_sched = generate_schedule_template(
                    cfg,
                    fmt="windows",
                    time_str="23:45",
                    python_cmd=spaced_py,
                )
                self.assertTrue(win_sched.command.startswith("schtasks /Create /SC DAILY /TN "))
                self.assertIn("/ST 23:45 /F", win_sched.command)
                self.assertIn(r'\"C:\Program Files\Python313\python.exe\"', win_sched.command)
                self.assertIn("^&", win_sched.command)
                # `%` warning emitted on Windows.
                self.assertTrue(any("%" in w for w in win_sched.warnings))

                # Live Windows cmd.exe check: prove cmd.exe does NOT split on `&` and passes exact `/TR`!
                if sys.platform == "win32":
                    tail = win_sched.command.removeprefix("schtasks ")
                    probe_cmd = (
                        f'cmd.exe /d /s /c ""{sys.executable}" '
                        f'-c "import json,sys;print(json.dumps(sys.argv[1:]))" {tail}"'
                    )
                    proc = subprocess.run(
                        probe_cmd,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    argv_seen = json.loads(proc.stdout)
                    tr_idx = argv_seen.index("/TR")
                    self.assertEqual(
                        argv_seen[tr_idx + 1],
                        f'"{spaced_py}" -P -m metis maintain --vault "{vault.resolve()}"',
                    )

                # 2. POSIX `cron` escapes `%` as `\%` and quotes spaced vault path cleanly.
                cron_sched = generate_schedule_template(
                    cfg,
                    fmt="cron",
                    time_str="06:05",
                    python_cmd="/Users/Jane Doe/venv/bin/python",
                )
                self.assertTrue(cron_sched.command.startswith("5 6 * * * "))
                self.assertIn(r"100\%", cron_sched.command)
                self.assertIn("'/Users/Jane Doe/venv/bin/python'", cron_sched.command)

                # 3. macOS `launchd` produces valid XML parseable by stdlib `plistlib.loads`!
                launchd_sched = generate_schedule_template(
                    cfg,
                    fmt="launchd",
                    time_str="07:20",
                    python_cmd="/Users/Jane Doe/venv/bin/python",
                )
                parsed_plist = plistlib.loads(launchd_sched.template.encode("utf-8"))
                self.assertEqual(parsed_plist["StartCalendarInterval"], {"Hour": 7, "Minute": 20})
                self.assertEqual(parsed_plist["WorkingDirectory"], str(vault.resolve()))
                self.assertEqual(
                    parsed_plist["ProgramArguments"],
                    [
                        "/Users/Jane Doe/venv/bin/python",
                        "-P",
                        "-m",
                        "metis",
                        "maintain",
                        "--vault",
                        str(vault.resolve()),
                    ],
                )
                # Log paths live strictly outside the vault!
                out_log = Path(parsed_plist["StandardOutPath"]).resolve()
                with self.assertRaises(ValueError):
                    out_log.relative_to(vault.resolve())

    def test_schedule_validation_errors(self) -> None:
        self.assertEqual(parse_schedule_time("00:00"), (0, 0))
        self.assertEqual(parse_schedule_time("23:59"), (23, 59))
        for bad_time in ("24:00", "12:60", "3:00", "03:5", "noon", ""):
            with self.assertRaises(ValueError):
                parse_schedule_time(bad_time)

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            err = io.StringIO()
            with redirect_stderr(err):
                rc_time = cli_main(["schedule", "--format", "hermes", "--time", "25:00", "--vault", str(vault)])
            self.assertEqual(rc_time, 2)
            self.assertIn("error:", err.getvalue())

            err2 = io.StringIO()
            with redirect_stderr(err2):
                rc_strict = cli_main(["schedule", "--format", "cron", "--vault", str(vault), "--strict"])
            self.assertEqual(rc_strict, 2)
            self.assertIn("error:", err2.getvalue())

    def test_schedule_bug_hunter_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Two vaults with identical vault_name get distinct job names (SHA-256 suffix).
            v1 = Path(tmp) / "v1"
            v2 = Path(tmp) / "v2"
            _write(v1 / CONFIG_FILENAME, "[vault]\nname = 'MyBrain'\n")
            _write(v2 / CONFIG_FILENAME, "[vault]\nname = 'MyBrain'\n")
            s1 = generate_schedule_template(load_config(v1, require_file=True), fmt="hermes")
            s2 = generate_schedule_template(load_config(v2, require_file=True), fmt="hermes")
            self.assertNotEqual(s1.job_name, s2.job_name)

            # 2. Hermes template includes custom exclude_paths, custom visibility, `--vault` on note/proposals,
            #    and sanitizes `vault_name` containing triple backticks/quotes.
            v3 = Path(tmp) / "Vault $Test"
            _write(
                v3 / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[vault]",
                        'name = \'My ``` "Brain"\'',
                        "[privacy]",
                        'exclude_paths = ["restricted"]',
                        'private_visibility_values = ["private", "secret"]',
                    ]
                ),
            )
            cfg3 = load_config(v3, require_file=True)
            h3 = generate_schedule_template(cfg3, fmt="hermes", python_cmd="python3")
            self.assertIn("`restricted/`", h3.template)
            self.assertIn("`visibility: secret`", h3.template)
            self.assertIn("metis note read|create|edit --vault", h3.template)
            self.assertIn("metis proposals list --vault", h3.template)
            # `$Test` is single-quoted in POSIX shell commands so bash never expands `$Test`.
            self.assertIn("'$Test'" if "$Test" == str(v3) else "'", h3.command)

            # 3. Control characters (e.g. BEL `\x07`) rejected in python_cmd.
            with self.assertRaises(ValueError):
                generate_schedule_template(cfg3, fmt="launchd", python_cmd="python\x07")

            # 4. Windows >261 char `/TR` emits advisory warning.
            long_py = "C:\\" + ("VeryLongDirectoryName\\" * 12) + "python.exe"
            win_long = generate_schedule_template(cfg3, fmt="windows", python_cmd=long_py)
            self.assertTrue(any("261-character limit" in w for w in win_long.warnings))

            # 5. Launchd invalid runtime_state_dir inside vault emits warning and valid plist.
            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(v3 / ".inside")}):
                ld_warn = generate_schedule_template(cfg3, fmt="launchd", python_cmd="python3")
                self.assertTrue(any("runtime_state_dir is invalid" in w for w in ld_warn.warnings))
                parsed = plistlib.loads(ld_warn.template.encode("utf-8"))
                self.assertNotIn("StandardOutPath", parsed)

            # 6. Hermes schedule honors custom `[proposals] protected_files` (e.g. mind/memory.md).
            v4 = Path(tmp) / "custom_protected"
            _write(
                v4 / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[proposals]",
                        'protected_files = ["mind/profile.md", "mind/decisions.md", "mind/memory.md", "wiki/charter.md"]',
                    ]
                )
                + "\n",
            )
            cfg4 = load_config(v4, require_file=True)
            h4 = generate_schedule_template(cfg4, fmt="hermes", python_cmd="python3")
            self.assertIn(
                "NEVER edit `mind/profile.md`, `mind/decisions.md`, `mind/memory.md`, or `wiki/charter.md` directly.",
                h4.template,
            )
            self.assertNotIn("(+ `wiki/index.md`), `mind/memory.md`", h4.template)
            self.assertIn("--target <target>", h4.template)


if __name__ == "__main__":
    unittest.main()
