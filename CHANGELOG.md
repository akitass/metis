# Changelog

All notable changes to Metis are documented in this file.

## [0.3.1] - 2026-12-08

### Fixed
- **Windows `stdin` UTF-8 / mojibake fix (`metis/__main__.py`):** Reconfigured `sys.stdin` alongside `stdout`/`stderr` to UTF-8 and switched hook JSON input parsing (`_read_stdin_json`) to raw `sys.stdin.buffer.read().decode("utf-8", errors="replace")` with UTF-8 BOM trimming and fail-open handling for closed/non-TTY streams, eliminating mojibake for non-ASCII (e.g. Turkish) characters in `Stop` (`stream/`) traces and `PreInvocation` FTS5 queries under Windows `cp1252`/`cp1254`. Verified `note create --stdin` and `note edit --stdin` raw UTF-8 + CRLF preservation under non-UTF-8 defaults.

### Added
- **Configurable `[proposals].protected_files` (`metis/config.py`, `metis/writer.py`, `metis/distill.py`, `metis/schedule.py`, `metis/doctor.py`, `docs/REFERENCE.md`):** Approval-gated files are now configurable in `config.toml` under `[proposals] protected_files` (defaulting to `["mind/profile.md", "mind/decisions.md"]`, or configured `mind_files` equivalents, for full backward compatibility with v0.3.0 vaults). Users can add `"mind/memory.md"` or other vault-relative `.md` paths to block direct writes and route updates through `mind/proposals.md`.
- **Optional `metis init --scaffold` flag (`metis/onboarding.py`, `metis/__main__.py`):** Pre-creates all configured optional folders (`01-inbox`, `02-projects`, `03-areas`, `04-archive`, `stream`, `wiki`, `private`) and `wiki/index.md` up front when desired.

### Changed
- **Thinking-partner `vault_agents.md` template (`metis/templates/vault_agents.md`):** Rewrote the vault instruction template into two distinct layers — conversational thinking-partner behavior on top (peer tone, no unsolicited file/diff/tool dumps, reasoned pushback, cross-note linking, clear separation of preferences/state/raw notes) and low-jargon background memory & safety mechanics below — while preserving `init --adopt` marker and section compatibility.
- **Lazy / on-demand folder creation in `metis init` (`metis/onboarding.py`):** Default `metis init` now creates only core structure and files (`config.toml`, `AGENTS.md`, `CLAUDE.md`, and `mind/`). Numbered default folder names (`01-inbox`, `02-projects`, `03-areas`, `04-archive`) and `stream`, `wiki`, `private` remain configured in `config.toml` and are created automatically on first write; `doctor`, `lint`, `compact`, `search`, `maintain`, and hooks cleanly tolerate missing optional folders.

## [0.3.0] - 2026-12-07

### Added
- **OpenAI Codex adapter (`metis/adapters/codex.py`):** Non-destructive, idempotent `.codex/hooks.json` (`SessionStart`, `UserPromptSubmit`, `Stop` with `matcher`/`hooks` wrappers) and stdlib-only `.codex/config.toml` `[features] hooks = true` updater.
- **NousResearch Hermes Agent adapter (`metis/adapters/hermes.py`):** Vault-local `.hermes/skills/metis-memory/SKILL.md` plus Gateway `HOOK.yaml` + `handler.py` forwarding events to the deterministic `metis hook ... --adapter hermes` CLI bridge without touching `~/.hermes/` or inventing unsupported JSON hook files.
- **Zero-destructive vault adoption (`metis init --adopt` & `--dry-run`):** Auto-discovers existing Obsidian/Markdown folders (`00-Inbox`, `Wiki`, `Notes`, `Private`, etc.) for `config.toml`, preserves `.obsidian/` and existing notes untouched, and integrates existing `AGENTS.md`/`CLAUDE.md` idempotently via `<!-- metis:start --> ... <!-- metis:end -->` markers.
- **Deterministic maintenance (`metis maintain`):** Single-command, zero-LLM pipeline (`index` -> `compact` -> `doctor` -> `distill` queue summary) with strict zero-write `--dry-run`, `--no-python-probe`, `--strict`, and `--json`.
- **Read-only scheduler templates (`metis schedule`):** Generates copy-paste templates for `hermes`, `cron`, `windows` (`schtasks`), and `launchd` without ever touching OS schedulers or `~/.hermes/`.
- **Open-source release packaging & CI:** MIT `LICENSE`, PyPI metadata in `pyproject.toml`, cross-platform GitHub Actions CI (`ubuntu`, `macos`, `windows` x Python 3.11–3.13), `CONTRIBUTING.md`, `CHANGELOG.md`, and bilingual `README.md` / `README.tr.md`.

### Changed
- **Harness-agnostic hook core:** Replaced client-specific branches in `metis/hooks.py` with a central adapter registry in `metis/adapters/__init__.py`.
- **Extended `metis doctor`:** Added strictly read-only audits for Codex (`.codex/hooks.json` + `.codex/config.toml` feature flag) and Hermes (`SKILL.md` frontmatter, `HOOK.yaml` events, and AST-only `handler.py` checks).
- **Interactive onboarding:** Prompts for adapter selection (`antigravity`, `claude`, `codex`, `hermes`, `all`, `none`) when `--adapter` is omitted while keeping `antigravity` as the non-interactive default to avoid creating unused client folders.

## [0.2.0] - 2026-12-06

### Added
- **Per-turn FTS5 injection & adapter layer:** `metis hook pre-invocation` (`PreInvocation` / `UserPromptSubmit`), `metis/adapters/` (`antigravity`, `claude`, `plain`), and `metis setup`.
- **Proposals workflow (`metis proposals`):** `list`, `approve`, and `reject` commands with crash-safe target-first updates for protected `profile.md` and `decisions.md`.
- **Lossless verbatim compaction (`metis compact`):** Archives overflowing `mind/` entries and old `stream/` logs with fingerprint verification and `--dry-run` support.
- **Optimistic-locking note I/O (`metis note`):** `read`, `create`, and `edit` commands with raw-byte SHA-256 verification, atomic writes, and CRLF preservation.
- **Read-only diagnostics (`metis doctor`):** End-to-end audit covering config boundaries, installed hooks, read-only SQLite FTS5 (`?mode=ro`) privacy-leak detection, compaction hygiene, and vault lint.

## [0.1.0] - 2026-12-06

### Added
- Initial local-first, zero-dependency second-brain engine for Obsidian vaults and CLI AI agents.
- Config-driven vault paths (`config.toml`), fail-closed `PrivacyGuard`, out-of-vault SQLite FTS5 indexing and tiered `search`, `SessionStart`/`Stop` lifecycle hooks, on-demand `distill`, 0-token `lint`, and guided `init` onboarding.
