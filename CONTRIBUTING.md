# Contributing to Metis

Thank you for your interest in contributing to Metis. Keep pull requests small, focused, and aligned with the engine's design invariants.

## Development Setup

Metis targets **Python 3.11+** and has **zero external dependencies**.

```bash
git clone https://github.com/akitass/metis.git
cd metis
pip install -e .
```

Run the full test suite:

```bash
python -m unittest discover -s tests -v
```

## Engineering Invariants

Every contribution must uphold these rules:

1. **Zero external dependencies:** Engine code, adapters, and tests use the Python 3.11+ standard library only (`pyproject.toml` keeps `dependencies = []`).
2. **Config-driven paths (zero hardcoding):** Never hardcode vault directory or core file names (`mind/`, `01-inbox/`, `private/`, etc.). Resolve every path through `VaultConfig` (`metis/config.py`).
3. **Fail-closed privacy boundary:** Notes under `paths.private`, `privacy.exclude_paths`, hidden dot-paths (`.obsidian/`, `.git/`, etc.), or notes with private frontmatter visibility (`visibility: private` by default) must never enter hooks, FTS5 indexing, search, `lint`, `compact`, `distill`, or `maintain`. Reject symlinks/junctions escaping the vault or pointing into private paths.
4. **Out-of-vault runtime state:** SQLite FTS5 databases, cursors, and caches live strictly outside the vault (`config.runtime_state_dir`).
5. **Cross-platform Windows/POSIX safety:** Handle UTF-8 (`utf-8-sig` where user-edited config files may carry a BOM), preserve CRLF/LF where appropriate, avoid POSIX-only shell quoting (`format_python_command_for_shell`), and keep hook stdout pure ASCII-escaped JSON.
6. **Read-only means zero writes:** `metis doctor`, `metis schedule`, and `--dry-run` modes must never create, modify, or touch vault files, SQLite databases, OS schedulers, or user home directories.
7. **System surface in English:** Code, CLI flags, config keys, templates, docs, and tests stay in English (localized README translations live in sibling files like `README.tr.md`).

## Adding a New Client Adapter

Client-specific logic belongs strictly under `metis/adapters/`—never add client-specific branches to `metis/hooks.py`:

1. Create `metis/adapters/<client>.py` implementing the `HookAdapter` protocol (`parse_session_start`, `format_session_start`, `parse_pre_invocation`, `format_pre_invocation`, `parse_stop`) plus an idempotent, non-destructive `install_<client>_adapter(vault_root, *, python_cmd=...) -> list[Path]`.
2. Only generate configuration formats verified against the target client's real specification; never invent unverified hook schemas or mutate files outside the vault.
3. Register the adapter and its `AdapterInstallSpec` in `metis/adapters/__init__.py`.
4. Add a strictly read-only health audit for the new adapter in `metis/doctor.py` (never execute untrusted vault scripts during `doctor`).
5. Add unit tests covering event translation, privacy boundaries, idempotent installation, Windows quoting, and read-only `doctor` failure modes.

## Pull Request Checklist

- [ ] All unit tests pass (`python -m unittest discover -s tests -v`).
- [ ] New behavior includes regression tests (including custom `config.toml` paths and privacy boundary checks).
- [ ] Clean wheel install works outside the repository (`pip install .` + `metis --help`).
- [ ] No personal paths, secrets, or local workshop files are included in the diff.
