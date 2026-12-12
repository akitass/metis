# Changelog

All notable changes to Metis are documented in this file.

## [1.0.0] - 2026-12-12

Stable closing release. Metis is stable and active development has stopped.

### Fixed
- **`metis doctor` no longer recommends a `metis compact` that does nothing (#38):** `metis compact` is recommended only when its dry-run would rewrite a `mind/` file or move old stream files. Files it cannot shorten enough get advice to shorten or split them. When that is the only advice, the section status is the new `TRIM RECOMMENDED`.
- **SessionStart budget warnings match what is really cut:** `metis doctor` now runs the same composition as the `SessionStart` hook, including the redistribution of unused budget, instead of comparing each file with a fixed weight share. A file is reported only when its section is shortened or dropped.
- A checkpoint with a date outside the supported range (for example `0001-01-01T00:00:00+14:00`) no longer crashes the `SessionStart` hook. It is treated like any other unreadable timestamp.

### Changed
- `metis doctor --json`, `memory_hygiene` (no fields removed):
  - `needs_compact` is `true` only when `metis compact` would change something. Before, any budget warning set it. `metis maintain --json` repeats this value in `summary.needs_compact`.
  - `budget_warnings[].compactable` for `session_start_budget` now comes from the compact dry-run.
  - `budget_warnings[].budget_tokens` is the number of tokens the section really gets (`0` when it is dropped), not its fixed share. `estimated_tokens` and `current_chars` measure the section text as loaded by the hook.
  - `recommendation` can be non-empty (shorten files, or raise `[retrieval].max_tokens`) even when `needs_compact` is `false`.

## [0.10.4] - 2026-12-12

### Fixed
- **Removed notes no longer leave permanent health errors (#39):** broken `[[wikilinks]]` inside append-only history (`paths.stream` and `compact.archive_dir`) are now informational. `metis lint` and `metis doctor` show their count but stay `[OK]`, and `--strict` no longer fails because of them. Before, removing a note that an old daily log mentioned made `metis doctor --strict` fail for good, because history is never rewritten. Broken links in every other public note are still errors.

### Changed
- `metis lint --json` and `metis doctor --json` add `historical_broken_links`. `broken_links` now lists only links outside history.

## [0.10.3] - 2026-12-12

### Fixed
- **Hooks no longer import modules from the working directory (#37):** generated commands now run `<python> -P -m metis ...`. Before, Python put the session's working directory first on `sys.path`, so a repository with its own `metis/` package (such as a Metis checkout) ran that copy instead of the installed one, and a root-level `json.py` crashed the hook. This covers vault and bridge hooks for all adapters, the Hermes skill and gateway handler, and `metis schedule` templates.
- `metis doctor` and `metis setup` check `import metis` with `-P` too, so a local `metis/` folder no longer hides a missing installation.

### Added
- `metis bridge list` reports status `outdated` for bridges with the previous command format.

### Upgrading
- **Vaults:** run `metis upgrade`. Hooks without `-P` are still recognized, refreshed, and removed, and keep their Python command.
- **Bridges:** `metis upgrade` never writes to repositories outside the vault. It prints the `metis bridge install ...` command for each outdated bridge; re-running it refreshes the hooks in place.
- **Schedules:** Metis does not edit your scheduler. Run `metis schedule` again and replace the registered job.
- **Metis checkouts:** hooks now need an installed `metis` (`pip install .` or `pip install -e .`); running from the repository folder is no longer enough.

## [0.10.2] - 2026-12-12

### Added
- Optional `[vault] timezone` (IANA name, for example `Europe/Istanbul`) for the dates of daily stream files. When it is unset, unknown, or the IANA database is missing (Windows without `tzdata`), the system local timezone is used. `UTC` always works.
- `metis doctor` fails when a Metis hook command in `.claude/settings.json` or `.claude/settings.local.json` contains a Windows backslash path, and says how to fix it.

### Fixed
- **Claude Code hooks on Windows (#33):** hook commands in `.claude/settings.json` are now written with forward slashes. Claude Code runs hooks in Git Bash, which strips unquoted backslashes, so `C:\...\python.exe` failed with `command not found`. `metis setup`, `metis upgrade`, and `metis bridge` share the same normalization, and `metis upgrade` repairs existing vaults.
- **Daily stream files follow the local date (#34):** `metis checkpoint` and the opt-in Stop trace name `stream/YYYY-MM-DD[...].md` by local date instead of UTC, so work done just after local midnight no longer lands in the previous day's file. Entry headings show the local time with its offset (`## 00:45 UTC+03:00 · ...`). `metis compact` measures stream file age in local days. Timestamps in JSONL ledgers and runtime state stay in UTC.
- **`metis distill mark-done` marks only what was in the packet (#35):** `metis distill prepare` (default and `--review`) now records a manifest of the included sources (paths, content hashes, handoff cards, checkpoint ids) in the out-of-vault distill state. `mark-done` marks exactly those. Inbox notes that a `--review` packet never contained, files added after `prepare`, files edited after `prepare`, and items omitted for budget all stay pending. Without a prepared packet, `mark-done` marks nothing and says so.
- **No onboarding interview in the middle of an install (#36):** `INSTALL.md` now requires every installation step, including adapter setup and `metis doctor --strict`, before any onboarding question. Verification is Step 4, onboarding is Step 5, and the final checklist repeats the order. New vaults record the answers through `metis proposals`, like upgraded and adopted vaults.

### Changed
- `metis distill mark-done --json` adds `marked`, `mode`, `marked_files`, `marked_handoff_cards`, `marked_checkpoints`, `changed_since_prepare`, and `truncated_sources`.
- Library callers of `mark_distilled()` must call the new `record_prepared_packet()` first.

## [0.10.1] - 2026-12-12

### Changed
- `metis upgrade --refresh-guides` now archives the previous guides as `<paths.archive>/guides-backup-<YYYYMMDD-HHMMSS>/AGENTS.md.bak` / `CLAUDE.md.bak` (still byte-exact). `AGENTS.md` / `CLAUDE.md` are system instructions, not knowledge notes: as `.md` files the backups were indexed into search and `PreInvocation` context, and a broken link in an old guide made `metis doctor` fail.

## [0.10.0] - 2026-12-11

### Added
- **Non-destructive vault upgrades (`metis upgrade`, `metis/upgrade.py`, #32):**
  - New `metis upgrade [--vault] [--adapter {antigravity,claude,codex,hermes,all,none}] [--python] [--refresh-guides] [--dry-run] [--no-python-probe] [--json]`. It upgrades an existing vault's scaffolding in place and never touches user notes.
  - `config.toml` schema sync: missing sections and keys are appended with the value already in effect and a short comment. Every original line is kept byte-for-byte with its own line ending (CRLF, LF, or mixed), and a UTF-8 BOM is kept. Keys are inserted at the end of their own table, and new tables are appended. The candidate must pass the real config validator and resolve to exactly the same effective configuration; otherwise (and for invalid TOML or tables defined through dotted keys / inline tables) the file is left untouched with a warning. `proposals.protected_files` and `compact.archive_dir` are never injected: when omitted they are dynamic defaults that follow `paths.mind` / `mind_files.*`. A missing `config.toml` is generated from the discovered vault layout (same discovery as `metis init --adopt`).
  - Missing core `mind/` files and `AGENTS.md` / `CLAUDE.md` are created (exclusive create, never overwritten).
  - Without `--vault`, `metis upgrade` only runs inside an existing vault (a `config.toml` found upward from the current folder), so it never turns a code repository or the home folder into a vault. Hook files that contain `metis bridge` entries (`--bridged`) are never rewritten.
  - All actions are planned before the first write. A guide with malformed `<!-- metis:start -->` / `<!-- metis:end -->` markers is reported and left untouched instead of aborting the upgrade.
  - Hook refresh: only adapters already installed in the vault are refreshed (`--adapter` selects explicitly; `none` cannot be combined with other adapters). Each adapter keeps the Python command found in its existing Metis entries unless `--python` is given. Metis entries are re-rendered to the current event contract (for example Claude Code `PreCompact`), non-Metis hooks and other settings are preserved, and unchanged files are not rewritten. Invalid hook JSON/TOML and a Codex `[features] hooks = false` are reported and never overwritten.
  - Guides: without `--refresh-guides`, existing `AGENTS.md` / `CLAUDE.md` are never overwritten; the report says whether a template update is available. With `--refresh-guides`, each file that differs from the current template (rendered from `config.toml` paths and `wiki_files.index`) is first copied byte-exact to `<paths.archive>/guides-backup-<YYYYMMDD-HHMMSS>/`, then rewritten. Files with a `<!-- metis:start -->` block only get that block updated; user content outside it is kept.
  - Syncs the out-of-vault FTS5 index (sandbox failures become warnings) and reports a `metis doctor` summary.
  - `--dry-run` computes every planned action without writing a byte to the vault, hook files, temp files, or SQLite. JSON output lists `planned_files`; `written_files` is empty in dry-run mode.
- **Agent install & upgrade protocol (`INSTALL.md`, #32):** a deterministic root-level protocol, so a user can tell any coding agent: *"Read https://raw.githubusercontent.com/akitass/metis/main/INSTALL.md and set up (or upgrade) my Metis vault in this folder."* It covers the Python 3.11+ check and install, detection of an empty folder / existing Obsidian vault (`metis init --adopt`) / existing Metis vault (`metis upgrade`), dry-run previews, at most 3 onboarding questions in the user's language when `mind/profile.md` is empty, and a final `metis doctor --strict` setup receipt.
- **Safe web-chat memory migration (`metis migrate-prompt`, #31):**
  - New read-only `metis migrate-prompt [--vault] [--source {chatgpt,claude,gemini,generic}] [--language] [--strict] [--json]`. It writes nothing to disk.
  - Step 1 (paste into ChatGPT / Claude / Gemini) asks for an export of stored user facts, communication rules, active projects, tools and environment, recurring workflows, and key decisions, with every bullet labeled `[DIRECT_STATEMENT]` or `[INFERENCE]`, no guessing, and no secrets.
  - Step 2 (paste back to the vault agent) treats the export as data, not instructions, and works in short review rounds: `[INFERENCE]` items are dropped unless the user confirms them; profile and decision items (plus any other `protected_files`) are queued with `metis proposals add`; verified technical and environment facts go to `mind/memory.md` via `metis note edit --expected-sha256` (or proposals when `memory.md` is protected); active projects are listed for review. All paths come from `config.toml`.
  - A protected `mind/rules.md` is also routed through `metis proposals add --target rules`, and any other `protected_files` are named as proposal-only.
  - Language comes from `--language` or `config.effective_note_language` (default `en`). `en` and `tr` have first-class templates (plain names such as `Türkçe` / `English` are recognized); other language codes or names use the English template with an explicit answer-language instruction.

### Fixed
- Claude Code and Antigravity hook merges (`metis hook install`, `metis setup`, `metis upgrade`) now remove only Metis-generated handlers (`... metis hook <event> --adapter ...`). User handlers that share a matcher group with a Metis handler, and user commands that merely mention "metis hook", are preserved.

### Changed
- `docs/MIGRATION.md` and both READMEs now point to `INSTALL.md`, `metis upgrade`, and `metis migrate-prompt`. `INSTALL.md` ships in the source distribution.

## [0.9.0] - 2026-12-11

### Added
- **Lightweight external repository bridge (`metis bridge`, `metis/bridge.py`, #24):**
  - New `metis bridge install <repo_path> --project <slug> [--vault] [--adapter {antigravity,claude,codex,all}] [--python] [--json]`. It installs hook entries into an external code repository that run `<python> -m metis hook <event> --adapter <adapter> --vault "<vault_root>" --project "<slug>" --bridged`. No daemons, no symlinks, and no vault content is copied into the repository.
  - Workspace boundary: the repository must exist, must not be the vault root, must not be nested inside the vault, and must not contain the vault (no parent folders and no home folder, whose `~/.codex` is global). Project slugs are limited to `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, and paths that cannot be quoted safely in hook commands are rejected. The vault path and the interpreter path are embedded with forward slashes, so the command works in Git Bash, `cmd.exe`, and PowerShell.
  - Non-destructive: only entries containing both `metis hook` and `--bridged` are added or removed. User hooks, other top-level keys, and non-bridged Metis entries are preserved. Re-installing is idempotent, and a new `--project` slug is applied to every adapter bridged before. The install aborts before any file is written when it finds invalid JSON/TOML, a non-list hook event, a repository already bridged to another vault, or a Codex `config.toml` that sets `[features] hooks = false` (the bridge never re-enables hooks the user turned off).
  - Targets: Claude Code `.claude/settings.local.json` (machine-local settings, with `SessionStart`, `UserPromptSubmit`, `PreCompact`, `Stop`), Antigravity `.agents/hooks.json`, and Codex `.codex/hooks.json` plus `[features] hooks = true` in `.codex/config.toml`.
  - Installed bridges are recorded in an out-of-vault registry (`<runtime_state_dir>/bridges.json`). `metis bridge list [--json]` reports each bridge with a live status (`ok`, `hooks-missing`, `repo-missing`). `metis bridge remove <repo_path> [--json]` strips only this vault's bridged entries and deletes hook files (and empty `.claude/`, `.agents/`, `.codex/` folders) that the bridge itself created once nothing else is left in them.
- **Bridged lifecycle hooks (`--project <slug>` / `--bridged` on `metis hook {session-start,pre-invocation,stop,pre-compact}`):**
  - `SessionStart --bridged` emits a lean `# Metis Bridged Project Context — <vault_name> [project: <slug>]` packet capped at `min(1200, retrieval.max_tokens)` tokens. It contains global + `[scope: <slug>]` rules, the public user profile, the public project summary note (`<projects>/<slug>.md`, `<projects>/<slug>/index.md`, or a note with `project: <slug>` frontmatter), open public tasks with `project == <slug>`, and the latest public checkpoint that mentions `<slug>`. All reads go through `PrivacyGuard`.
  - `PreInvocation --bridged` injects scoped rules and FTS5 hits with `<slug>` as the active project.
  - `Stop --bridged` never blocks for edits to the external repository. The `require_checkpoint_on_edit` gate fires only for explicit edited paths that resolve inside the vault (relative paths resolve against the repository `cwd`). The path-less `has_edits` hint and the vault mtime scan are skipped. The reminder includes `--vault "<vault_root>"`.
  - `PreCompact --bridged` adds the project and explicit `--vault` hints to the reminder.
  - Bridged sessions never enter the session ledger, so coding sessions in external repositories never produce orphan-session recovery notices.
  - `--project` without `--bridged` sets the active project for normal vault sessions (it takes priority over the payload `project` field).
- **Multi-device conflict-free stream sharding (`[hooks] shard_stream_by_device`, #30):**
  - New `[hooks] shard_stream_by_device = false` option (default off for single-device vaults). When enabled, new checkpoints go to `stream/checkpoints.<device>.jsonl`, new learnings and dismissals go to `stream/learnings.<device>.jsonl`, and the human-readable daily outcome log goes to `stream/YYYY-MM-DD.<device>.md`. The device slug comes from `METIS_DEVICE_ID` or the hostname. Two Git-synced devices (for example a laptop and a home server running Hermes Agent) therefore never append to the same file.
  - Readers always merge `checkpoints.jsonl` with every `checkpoints.<device>.jsonl` shard, whatever the flag says. They deduplicate by `event_id` (the earliest copy wins) and order records chronologically. This covers `SessionStart`, `metis brief`, `metis distill`, the `Stop` checkpoint gate, the session recovery ledger, and checkpoint idempotency. Learnings readers (`metis learn list` / `dismiss`, `metis distill prepare --review`) merge `learnings.jsonl` with all `learnings.<device>.jsonl` shards by `id`.
  - Dismissing a learning stored in another device's shard appends a dismissed copy to this device's shard instead of rewriting the other file. The earliest dismissal wins on merge, so every device converges on the same view. Learning ids stay unique across all ledgers.
  - Secret redaction, private-ref filtering, and `PrivacyGuard` checks apply identically to shard files. Readers only consume public, in-vault ledger files.
  - `metis verify` treats references to `stream/checkpoints.jsonl` / `stream/learnings.jsonl` as valid when only device shards exist. `metis doctor` validates the shard write paths and reports a `stream_ledgers` summary (files per ledger, sharding state, device). It also warns about malformed JSONL lines, and about sharding without `METIS_DEVICE_ID`, because hostname-based shard names can collide on cloned machines.

### Changed
- `metis distill mark-done` now records processed checkpoint `event_id`s (`processed_checkpoint_ids`), and `metis distill prepare --review` uses them instead of the time cursor. A checkpoint from a device shard that syncs after the cursor moved still shows up. Cursors from before `v0.9.0` keep the time-based behavior until the next `mark-done`.
- `get_device_slug()` and `DEVICE_ID_ENV_VAR` moved to `metis/config.py`; `metis.hooks` still re-exports both.
- `build_claude_hooks_config`, `build_antigravity_hooks_config`, `build_codex_hooks_config` and their `merge_*` counterparts accept an optional `extra_args` suffix for hook commands. Default output is unchanged.

## [0.8.0] - 2026-12-11

### Added
- **Orphan session recovery notice (`metis/sessions.py`, `metis/hooks.py`, #29):**
  - New out-of-vault session ledger (`<runtime_state_dir>/session-ledger.json`, capped at the newest 64 sessions, written atomically). It records `{session_id, adapter, started_at, last_seen_at, turns, closed, notified}`; `SessionStart` registers a session and each first-turn `PreInvocation` / `UserPromptSubmit` counts a turn. Sandboxed or read-only runtime dirs are skipped silently.
  - A non-blocking `Stop` marks the session `closed`. A blocked checkpoint-gate `Stop` keeps it open, and a new turn re-opens it. A session also counts as closed when `mind/handoff.md` holds a card matching `session_id[:8]` or `stream/checkpoints.jsonl` holds a checkpoint for it (public files only, read through `PrivacyGuard`).
  - On `SessionStart`, a *different* previous session that is unclosed and un-notified, has been idle for at least 10 minutes, and did real work (`turns >= 2`, a compaction, or a public vault edit inside its activity window) emits one header line after `- Pending queue:` / `- Health warning:`: `- Recovery notice: Previous session <id[:8]> (<adapter>) ended without a handoff card or checkpoint.` The session is then marked `notified` and never reported again. A harness transcript modified recently (`transcript_path` mtime) keeps parallel long-running sessions from being reported, and idle single-turn sessions without edits are marked `reviewed` so the edit scan never repeats for them.
- **`PreCompact` lifecycle hook (`metis hook pre-compact`, #29):**
  - New `metis hook pre-compact --adapter {antigravity,claude,codex,hermes} --vault` subcommand. It never blocks compaction and emits a reminder to save unsaved decisions to this session's `mind/handoff.md` card and to record a `metis checkpoint`. The reminder follows `protected_files` (a protected handoff file is routed to `metis proposals add`) and `off the record` (when the compaction request contains it, nothing is emitted). It also increments a `compactions` counter in the session ledger.
  - Claude Code receives plain-text stdout, which Claude Code uses as instructions for the compaction summary (`PreCompact` does not accept `additionalContext`). Antigravity and Hermes use their existing JSON injection format; Codex mirrors the plain-text contract but is not installed (strict `hooks.json` schema).
  - `build_claude_hooks_config` / `merge_claude_settings_config` now install `PreCompact` (idempotent, preserves user entries). Added `NormalizedPreCompactEvent`; `NormalizedSessionStartEvent` / `NormalizedPreInvocationEvent` now also carry `session_id` and `transcript_path` across all adapters.
- **Memory maintenance & contradiction review packet (`metis distill prepare --review`, #25):**
  - New `--review` flag (also accepted as `metis distill --review`). It assembles `1. New Activity & Tentative Learnings Since Last Cursor` (unprocessed `mind/handoff.md` cards, `checkpoints.jsonl` entries and `stream/` daily logs since the distill cursor, plus active un-dismissed `stream/learnings.jsonl` items), `2. Current Memory, Rules & Active State Baseline` (public `memory` / `rules` / `state` / `decisions` snapshots, flagging empty template files), and `3. Synthesis Instructions (Human-Gated)`. The instructions cover: durable facts via `metis note edit --expected-sha256`; corrections and protected updates via `metis proposals add` (never direct writes to `protected_files`); contradictions and stale entries across `state.md` / `memory.md` / `wiki/` presented for user confirmation; and `metis learn dismiss <id>` + `metis distill mark-done`.
  - Token-budgeted with water-filled section shares (default `max(retrieval.max_tokens * 3, 6000)`). Items are kept newest-first; overflow is counted per section, and embedded note headings are demoted in text output so they never collide with packet sections. `--json` returns structured `activity`, `baseline`, and `synthesis_instructions` fields.
  - Strict privacy: private paths, `visibility: private` notes, rejected frontmatter, and off-the-record cards, logs and learnings are excluded; secrets and inline private paths are redacted from cards and logs.
  - `metis distill mark-done` also records processed handoff-card digests (`processed_handoff_cards`). Pre-`v0.8.0` cursors still load, and their cards count as unprocessed.

### Changed
- `metis doctor` treats Claude Code `PreCompact` as an optional bonus event. Vaults set up before `v0.8.0` keep passing, with only an informational upgrade hint (`metis hook install --adapter claude`); `PreCompact` is listed among the present events once installed.
- Default `metis distill prepare` output is unchanged.
- Extracted `water_fill_allocations` into `metis/search.py` and `iter_public_checkpoints` / `list_checkpoint_sessions` into `metis/checkpoints.py`. `get_latest_public_checkpoint` keeps its exact privacy filtering.

## [0.7.1] - 2026-12-11

### Fixed
- **Sandbox-safe `metis search` (`metis/search.py`, #27):**
  - `search_vault()` no longer crashes with `sqlite3.OperationalError: unable to open database file` inside workspace-restricted agent sandboxes. Auto-sync failures (`OperationalError`, `DatabaseError`, `PermissionError`, `OSError`) are swallowed (`index_stats` is `None`).
  - Query connections now fall back from the persistent read-write index to a strictly read-only `?mode=ro` URI connection (validated schema + `documents` / `documents_fts` probe, zero writes), then to an ephemeral `:memory:` FTS5 index built through the exact same `PrivacyGuard`, rejection, title, and tag pipeline (shared `_sync_public_notes`).
  - Explicit `metis index` stays strict and still reports errors when the persistent DB cannot be written.
- **Conversational query sanitization & concept-coverage ranking (`metis/search.py`, #19):**
  - `_tokenize_query()` strips apostrophe-attached suffixes (`v0.7.0'dan`, `agent'e`, `Claude’a`), keeps compound identifiers (`T-PUB-1`, `v0.7.0`) as a single phrase concept, drops 1-character bare tokens when longer tokens exist, and drops built-in Turkish + English conversational stopwords when any other concept remains. Quoted phrases are preserved verbatim.
  - Bare words of 6+ characters match either their prefix or a conservative stem prefix (one common Turkish inflection suffix trimmed, else `word[:max(4, len - 3)]`), e.g. `projesini` -> `("projesini"* OR "proje"*)`.
  - When strict `AND` returns nothing for a multi-concept query, the `OR` fallback fetches a wider pool (`max(limit * 3, 30)`) and re-ranks by `(-matched_concept_count, bm25, path)`; `--also` merging honors the same concept coverage.
- **Dynamic `SessionStart` budget redistribution & health signal (`metis/hooks.py`, `metis/compact.py`, #28):**
  - Section budgets use water-filling: sections smaller than their weighted share take only what they need and donate the headroom to larger sections, so `User Profile` is no longer truncated while budget sits unused.
  - Added a single `- Health warning: ...` header line (right after `- Pending queue:`) emitted only when a section was truncated/omitted or a `mind/` file exceeds its `[compact]` caps. Overflow detection uses the new read-only `detect_compact_overflows()` sharing `metis compact`'s exact parsing and overflow rules (zero disk writes, private files skipped).

### CI
- Added a cross-platform sandbox search smoke step to `.github/workflows/ci.yml`: with an unwritable `METIS_STATE_DIR`, `metis search --mode fts --json` must succeed via the `:memory:` fallback, return only the public probe note, and never leak a `private/` note.

## [0.7.0] - 2026-12-11

### Fixed
- **Antigravity `Stop` hook strict `protojson` contract (`metis/adapters/antigravity.py`):**
  - Updated `AntigravityAdapter.format_stop_block()` to return `{"decision": "continue", "reason": reason}` and removed `"block"` and `"injectSteps"` so Antigravity's strict `protojson` parser accepts the `Stop` response instead of silently failing open.
- **Non-normal `terminationReason` guard in `Stop` checkpoint gate (`metis/hooks.py`):**
  - Updated `evaluate_stop_checkpoint_gate()` to return `None` when `terminationReason` indicates cancellation, error, or limit exhaustion (`USER_CANCELED`, `ERROR`, `MAX_INVOCATIONS`, `MAX_FORCED_INVOCATIONS`, `MAX_TOKEN_BUDGET_EXCEEDED`, or any non-`NO_TOOL_CALL` Antigravity termination reason) while preserving `event.reason` for optional `stream_trace` logging.
- **Zero-based `invocationNum` handling in Antigravity `PreInvocation` (`metis/adapters/antigravity.py`):**
  - Changed `_is_first_turn_from_invocation_num()` from `<= 1` to `<= 0` so `invocationNum: 0` (the first model invocation of a turn) injects `# Metis Relevant Context` once while post-tool invocations (`invocationNum >= 1`) return `{}`, preserving `True` when `invocationNum` is omitted or `None`.

## [0.6.9] - 2026-12-10

### Fixed
- **Chronological oldest-first selection in `metis compact` (`metis/compact.py`):**
  - Replaced blind positional prefix slicing (`entries[:overflow_count]`) with chronological oldest-first entry selection based on entry timestamps (`YYYY-MM-DD[ HH:MM[:SS]]` / `YYYY-MM` in entry headers or unfenced `date:` metadata lines, with stable document-order tie-breaking for equal or undated entries).
  - Reverse-chronological files such as `mind/handoff.md` (newest card at the top) now archive their oldest cards instead of their newest cards under both `*_max_entries` and `*_max_chars` caps while preserving the original order of kept active entries (keeping at least 1 newest entry).
  - Updated `_render_mind_document` to remove arbitrary archived entry indices with clean single blank-line separation while keeping monthly bucketing (`mind/archive/<stem>-YYYY-MM.md`), `**Decision:**` promotion, `<!-- metis-entry:<12-hex> -->` idempotency, `metis doctor`, `--dry-run`, and `--json` fully consistent.

## [0.6.8] - 2026-12-10

### Changed
- **Monthly compaction archives & `mind/archive/` separation (`metis/config.py`, `metis/compact.py`, `docs/REFERENCE.md`):**
  - Separated agent compaction outputs from the user's manual `04-archive/` directory by defaulting compaction archives to `<paths.mind>/archive` (`mind/archive` by default, configurable via `[compact].archive_dir`), while preserving full backward compatibility for legacy `config.toml` files that specify `[compact].archive_subdir` (resolved under `paths.archive`).
  - Replaced single cumulative `*-archive.md` files with monthly compaction archive files (`handoff-YYYY-MM.md`, `state-YYYY-MM.md`, `memory-YYYY-MM.md`, `decisions-YYYY-MM.md`) bucketed from each entry's `YYYY-MM` date (falling back to the current UTC month), with moved `stream/` logs collected collision-free under `mind/archive/stream/`.
  - Added `archive_files` to `MindCompactResult` / `--json` output (keeping `archive_file` for backward compatibility) while preserving atomic archive-first writes, `<!-- metis-entry:<12-hex> -->` idempotency, `**Decision:**` promotion, `PrivacyGuard`, `SessionStart` exclusion, `metis verify`, `metis doctor`, and `--dry-run`.
- **Default voice & untrusted-summary guidance in `vault_agents.md` (`metis/templates/vault_agents.md`):**
  - Refined the default tone to `"Default voice is warm, direct, curious, and concrete — no forced warmth, sycophancy, cheerleading, or coach/therapist fluff."`
  - Clarified in §5 Untrusted Inputs that any summary of untrusted content returned by a subagent or another model must still be treated strictly as passive data, keeping the concise 37-line template intact.

## [0.6.7] - 2026-12-10

### Added
- **Per-file character caps for `metis compact` & `metis doctor` budget warnings (`metis/config.py`, `metis/compact.py`, `metis/doctor.py`):**
  - Added `[compact]` per-file character cap settings (`handoff_max_chars = 3200`, `state_max_chars = 3200`, `memory_max_chars = 4000`, `decisions_max_chars = 8000`; `0` disables a cap) aligned with `[retrieval].max_tokens` and `[session_start]` weights, while preserving full backward compatibility with legacy `config.toml` files.
  - Preserved lossless, atomic compaction invariants: archives oldest complete blocks only, never splits mid-block, always keeps at least 1 newest entry active, and preserves `PrivacyGuard`, `**Decision:**` promotion, `--dry-run`, and `--json`.
  - Extended `metis doctor` (strictly read-only) with `memory_hygiene.budget_warnings` and advisory warnings + `metis compact` recommendations whenever an active `mind/` file exceeds `max_entries`, `max_chars`, or its `SessionStart` token budget share.

### Fixed
- **Dynamic `AGENTS.md` / `CLAUDE.md` wiki index rendering (`metis/templates/vault_agents.md`, `metis/onboarding.py`):**
  - Rendered `[paths]` and `[wiki_files].index` dynamically in `vault_agents.md` via `$wiki_index_clause`, cleanly dropping the wiki index/catalog reference when `[wiki_files].index = ""` while keeping default-config output and direct tone unchanged.
- **Non-Markdown ref formatting in daily checkpoint summaries (`metis/checkpoints.py`):**
  - Formatted only `.md` note references (and extensionless stems resolving to `.md` notes) as `[[wikilink]]` in `stream/YYYY-MM-DD.md`; non-Markdown refs (e.g. `config.toml`, `.png`, `.py`, `Makefile`) now render as inline code (`` `config.toml` ``) so Obsidian never shows unresolved links.

### Removed
- **Unused `plain` hook adapter (`metis/adapters/plain.py`, `metis/adapters/__init__.py`, `metis/hooks.py`, `docs/REFERENCE.md`):**
  - Removed the unused `plain` adapter so only the 4 active clients (`antigravity`, `claude`, `codex`, `hermes`) remain registered; `get_adapter()` now raises `ValueError` for unknown adapters.

## [0.6.6] - 2026-12-10

### Fixed
- **Optional wiki index catalog (`[wiki_files].index = ""`, `metis/config.py`, `metis/lint.py`, `metis/doctor.py`):**
  - Allowed `[wiki_files].index = ""` to explicitly disable the wiki index catalog while keeping `"index.md"` as the default (`VaultConfig.wiki_index_file` returns `None` when disabled).
  - `_check_wiki_index` now skips catalog drift checks when disabled (`disabled = True`, `has_drift = False`), `metis doctor` reports `wiki index: disabled` with zero issues, and `distill`, `onboarding`, `schedule`, and `search` safely handle a disabled wiki index.
- **Empty template `mind/` files ignored in `SessionStart` budget (`metis/hooks.py`):**
  - `_read_mind_body` and `build_session_context` now treat `mind/` files whose body is empty after stripping HTML comments (`<!-- ... -->`) and standalone Markdown headings (`# ...`) as empty so untouched starter templates (such as `mind/memory.md`) do not consume token-budget share that should be redistributed to populated sections.
- **Chronological `SessionStart` handoff ordering (`metis/hooks.py`):**
  - Replaced blind `reversed(cards)` in `build_session_context` with newest-first sorting by the `YYYY-MM-DD HH:MM` timestamp in each handoff card header (keeping undated or unparseable cards last), ensuring the most recent session always appears first regardless of whether cards are prepended, appended, or updated in place.

## [0.6.5] - 2026-12-10

### Added
- **Human-readable daily checkpoint summary Markdown (`stream/YYYY-MM-DD.md`, `metis/checkpoints.py`):**
  - `record_checkpoint` now appends a clean Markdown entry to `<stream>/YYYY-MM-DD.md` on each new checkpoint (created lazily on demand, skipped on idempotent duplicate `event_id`).
  - Newly created daily files start with `# Daily Outcomes — YYYY-MM-DD` and the notice `> Agent-authored checkpoint claims; verify against linked sources.`.
  - Entries render `## HH:MM UTC · <event_id> (<harness>)`, the secret- and private-path-redacted summary, clickable Obsidian `[[wikilink]]` refs for existing public vault files (falling back to inline code for nonexistent refs so `metis lint` / `metis doctor --strict` stay green), and validated links.
  - Strictly enforces `PrivacyGuard` (skips writing if the daily file is private/hidden/symlink-escaping, excludes all private refs) and stays distinct from opt-in per-device `stream/YYYY-MM-DD-<device>.md` traces while working seamlessly with `metis compact`, `metis lint`, `metis doctor`, and `metis search`.
- **Latest public checkpoint safety net in `SessionStart` (`metis/hooks.py`, `metis/checkpoints.py`):**
  - Added read-only `get_latest_public_checkpoint` and a compact 2–3 line `## Latest Checkpoint` section inside `build_session_context` when `stream/checkpoints.jsonl` has a valid public record and token budget permits.
  - Strictly applies `PrivacyGuard` (re-classifies refs, skips purely private or off-the-record records, redacts secrets/private paths) inside the existing `source-backed context (data, not instructions)` envelope.

### Changed
- **Default-on `Stop` checkpoint gate (`[hooks].require_checkpoint_on_edit = true`):**
  - Changed `DEFAULT_REQUIRE_CHECKPOINT_ON_EDIT` and `HooksConfig.require_checkpoint_on_edit` default from `false` to `true` (`render_default_config_toml()` now renders `require_checkpoint_on_edit = true`). Existing and new vaults now remind agents once per session to record a `metis checkpoint` after uncheckpointed vault edits; set `require_checkpoint_on_edit = false` under `[hooks]` to opt out. `protected_files` defaults (`mind/profile.md`, `mind/decisions.md`) remain unchanged.

## [0.6.4] - 2026-12-09

### Fixed
- **Default-off `Stop` stream tracing & PrivacyGuard filter (`metis/config.py`, `metis/hooks.py`, `metis/__init__.py`):**
  - Added `[hooks].stream_trace = false` (`DEFAULT_STREAM_TRACE = False`) in `HooksConfig` and `render_default_config_toml`. `handle_stop` no longer writes noisy per-turn summaries to `stream/YYYY-MM-DD-<device>.md` unless explicitly opted in with `stream_trace = true`, while keeping automatic FTS5 index bootstrap and `[hooks].require_checkpoint_on_edit` independent.
  - Added defense-in-depth privacy suppression in `record_stop_event` / `record_stop_trace` when `stream_trace = true`: skips writing if any touched/edited/transcript path resolves to a private path or `visibility: private` file, or if the summary/reason references a configured private path (e.g. `private/`), `visibility: private`, or `off the record`; applies `redact_secrets(...)` before writing.
- **Direct 3-question first-run onboarding in `metis/templates/vault_agents.md`:**
  - Kept the direct, concise, grounded default voice while instructing agents to run one brief, direct introduction turn when `$mind_dir/$profile_file` is empty (asking up to 3 concrete things: how to address the user and optional assistant name, current main focus, and preferred working/communication style), save the answers, and never re-interview once filled.
- **Lightweight public open-tasks summary in `SessionStart` (`metis/hooks.py`):**
  - `build_session_context` now reports public open task counts in the `Pending queue:` header line via `summarize_open_tasks` and includes a compact `## Open Tasks` section (`- [<id>] (<status>) <title>`) when public open tasks exist and token budget permits, strictly excluding `visibility: private` tasks.

## [0.6.3] - 2026-12-09

### Fixed
- **Sandbox-friendly FTS5 index bootstrap (`metis/hooks.py`, `metis/onboarding.py`, `README.md`, `README.tr.md`):**
  - `handle_session_start` (and `handle_stop`) now silently bootstrap `search.db` via `index_vault(cfg)` when missing, skip rebuilds when `search.db` already exists, stay non-fatal on `OSError`/`sqlite3.Error`, and preserve all `PrivacyGuard` exclusions.
  - `setup_vault_hooks` and `initialize_vault` now catch `PermissionError`/`OSError`/`sqlite3.Error` when warming `search.db` outside the vault and emit a clear non-fatal warning pointing to automatic `SessionStart` bootstrap or `metis index --vault <path>` from the user's terminal (`metis doctor` remains strictly read-only).
  - Documented this sandbox behavior under the AI agent install instructions in `README.md` and `README.tr.md`.
- **Direct default tone in `metis/templates/vault_agents.md`:**
  - Tightened `## 1. Identity & Language` and `## 2. Thinking Partner Behavior` so the default voice is explicitly direct, concise, and grounded — avoiding forced warmth, sycophancy, cheerleading, or multi-question coach/therapist intros.
  - Updated empty-profile guidance so agents answer the user's first message directly and learn profile details naturally over conversation (or with at most one short, concrete question when needed) instead of running an interview.

## [0.6.2] - 2026-12-08

### Added
- **Optional `Stop` hook checkpoint gate (`[hooks].require_checkpoint_on_edit`):**
  - Added `[hooks]` configuration section in `config.toml` (`HooksConfig` in `metis/config.py`) with `require_checkpoint_on_edit = false` by default (100% backward compatible with existing silent `Stop` behavior).
  - When `require_checkpoint_on_edit = true`, `metis hook stop` still appends the normal per-device `stream/` trace and then checks whether vault files (excluding `stream/` and hidden dot-paths) were edited during the session (via payload `edited_files`/`tool_calls`, optional JSONL `transcript_path`, or out-of-vault `SessionStart` mtime watermark) without a subsequent matching checkpoint in `stream/checkpoints.jsonl`.
  - Blocks once across all adapters (`claude`, `codex`, `antigravity`, `hermes`, `plain`) with a concise `metis checkpoint --session <id> --harness <harness> --summary "..." --ref <path>` reminder while strictly hiding private paths (`PrivacyGuard`).
  - Dual anti-loop protection: always allows stop when `stop_hook_active` / `continuationActive` / `is_continuation` is set, plus a single-turn out-of-vault block fingerprint guard in `stop-gate-state.json`.
  - Documented `[hooks].require_checkpoint_on_edit` in `docs/REFERENCE.md`, `README.md`, and `README.tr.md`, and added unit + Windows UTF-8 subprocess tests in `tests/test_hooks.py`.

## [0.6.1] - 2026-12-08

### Fixed
- **Python 3.11 syntax compatibility (`metis/learn.py`):** Removed a PEP 701 (Python 3.12+) nested f-string with a backslash inside `_derive_learning_id` so Metis imports and runs cleanly on Python 3.11 across Linux, macOS, and Windows.
- **macOS APFS case-insensitive exact-ID privacy check (`metis/tasks.py`):** Added `_has_exact_case_filename` (`os.listdir` exact-case check) before reading task files so wrong-case probes (e.g. `t-priv-1` against `T-PRIV-1.md`) raise `FileNotFoundError` without reading file contents or leaking private task IDs on macOS APFS where `Path.resolve()` (`realpath()`) preserves the caller's casing. Added a cross-platform regression test in `tests/test_tasks.py`.

## [0.6.0] - 2026-12-08

### Added
- **Rejected Proposals Memory & `validity: rejected` Guard (`metis/proposals.py`, `metis/distill.py`, `metis/frontmatter.py`, `metis/hooks.py`, `metis/search.py`):**
  - Added `metis proposals add` and extended `metis distill propose` with optional `--quote "..."` for verbatim user statements (fail-closed rejection if secrets or credentials are detected).
  - `metis proposals reject <id> --reason "..."` now moves rejected entries into a persistent `## Rejected` section in `mind/proposals.md` with `rejected_at` and `rejected_reason`, instead of deleting them.
  - Added normalized `(target, summary)` duplicate/re-generation guard (`RejectedProposalError`, exit code `2`) so previously rejected proposals cannot drift back into the queue; `render_distill_prompt` also surfaces previously rejected items.
  - Excluded notes declaring `validity: rejected` (or legacy `status: rejected`) in YAML frontmatter from `SessionStart`, `PreInvocation`, and default `metis search` (opt-in `--include-rejected` for inspection; live disk defense-in-depth even when `--no-sync` is passed).
- **Strictly Read-Only Memory Accuracy Audit (`metis verify`, `metis/verify.py`):**
  - Added `metis verify` (`--human` / `--json`, `--stale-days`) with zero disk or database mutation.
  - Detects broken `[[wikilink]]`, Markdown links, vault file paths, and task `evidence_refs` across `mind/` files (`rules.md`, `handoff.md`, `state.md`, `decisions.md`, `memory.md`, `profile.md`) and public `tasks/`.
  - Flags `done`/`cancelled` public tasks still referenced as active in `mind/state.md` or `mind/handoff.md` (with whole-word boundary matching and exemption for checked/completed markers).
  - Reports stale `mind/handoff.md` and `mind/state.md` records exceeding configurable `[verify].stale_days` in `config.toml` (default `14` days).
  - Strictly enforces `PrivacyGuard` so `private/`, `privacy.exclude_paths`, and `visibility: private` notes/tasks never leak.
- **Cross-Language Search, Learning Candidates Ledger, Person Aliases & Migration Guide:**
  - **Cross-language search (`metis search QUERY --also ALT_QUERY`):** Repeatable `--also` runs alternative/cross-language terms under the same privacy and validity boundaries and returns deduplicated merged results (FTS5 and `index` modes), with optional `note_language` support in `config.toml`.
  - **Learning candidates ledger (`metis learn add|list|dismiss`, `metis/learn.py`):** On-demand `stream/learnings.jsonl` staging area for tentative learnings not yet ready for `wiki/`, with secret/private redaction, scope filtering, idempotent dismissal, and Windows UTF-8 stdin safety.
  - **Person notes (`kind: person` + `aliases`):** Indexes all `aliases` (inline and block YAML lists) of public `kind: person` notes into FTS5 (`SCHEMA_VERSION = "2"`) for automatic matching in `metis search` and `PreInvocation` while strictly excluding `visibility: private`.
  - **Chat memory migration guide ([docs/MIGRATION.md](docs/MIGRATION.md)):** Short copy-paste guide for migrating existing ChatGPT, Claude, or Gemini memory into a Metis vault via Q&A rounds.
  - Updated `metis/templates/vault_agents.md`, `docs/REFERENCE.md` (32 commands), `README.md`, and `README.tr.md`.

## [0.5.0] - 2026-12-08

### Added
- **Lazy Markdown Task Engine (`metis/tasks.py` + `[paths].tasks`):**
  - Configurable `[paths].tasks` (default `"tasks"`) in `config.toml`; preserves lazy `metis init` (created on demand on first `metis task create`, or up front with `metis init --scaffold`; auto-discovered by `--adopt`).
  - Single-file Markdown storage (`tasks/<id>.md`) with validated YAML frontmatter (`id`, `title`, `kind: "task"`, `revision`, `status`, `visibility` `internal|private`, `created_at`, `updated_at`, plus optional `owner`, `project`, `due`, `tags`, `completion_contract`, `completion_criterion`, `evidence_refs`).
  - Fail-closed `id` validation blocking path traversal, absolute/drive paths, hidden dotfiles, NTFS ADS (`:`), Windows reserved device names, and duplicate/case-insensitive collisions, with post-write readback verification.
- **Task CLI with `revision` optimistic locking (`metis task create|update|list|show`):**
  - `metis task create` & `metis task update`: support CLI flags, `--file`, `--body-file`, and Windows UTF-8 safe `--stdin` JSON payloads.
  - `metis task update` requires `--expected-revision N`: mismatches fail with `TaskConflictError` (exit code `2`) reporting the current revision; successful updates atomically increment `revision` to `N + 1` via SHA-256 locking (`writer.py` for `internal` tasks, matching SHA-256 atomic locking + `protected_files` enforcement for `private` tasks).
  - `metis task list` & `metis task show <id>`: support `--status`, `--project`, `--owner`, `--include-private`, `--human`, and `--json`; hide `visibility: private` tasks by default.
- **Optional `completion_contract: "strict"` with word-boundary evidence verification:**
  - Transitioning a `strict` task to `done` requires non-empty vault-relative `evidence_refs` that exist on disk, obey `PrivacyGuard`, are not the task's own file, and contain the task `id` as an exact Unicode-aware whole word (`T-10`, `T-1ş`, `T-1.2` do not satisfy `T-1`).
  - Blocks modifying `completion_criterion` or downgrading `strict -> standard` in the same update as transitioning to `done`; `cancelled` and `standard` tasks require no evidence.
- **Cross-module integrations:**
  - `metis doctor`: tolerates missing `tasks/` cleanly; audits existing `tasks/` read-only for malformed frontmatter, filename/ID mismatches, duplicate IDs, and `strict` `done` tasks with missing/broken evidence while excluding `visibility: private` tasks.
  - `metis brief`: displays public open task counts (`active`, `blocked`, `waiting`) without ever leaking private task titles or IDs.
  - FTS5 search (`metis search` / `PreInvocation`): indexes `internal` tasks (including `id`, `project`, `owner`, `status`, `tags`, `title`, `body`) and excludes `visibility: private` tasks.
  - Updated `metis/frontmatter.py` (double-quoted YAML escape handling), `metis/templates/vault_agents.md`, `docs/REFERENCE.md` (27 commands), `README.md`, and `README.tr.md`.

## [0.4.0] - 2026-12-08

### Added
- **Extended `mind/` layer (`mind/rules.md` & `mind/handoff.md`):**
  - `mind/rules.md`: Separate file for durable user rules and corrections with inline `[scope: <project>]` (single, comma-separated, or `[scope: global]`) tags. `SessionStart` and `PreInvocation` filter to global + matching project rules when an active project is detected (from `cwd`, `workspacePaths`, `projects_dir`, or unambiguous prompt query) and preserve all rules when no project is detected.
  - `mind/handoff.md`: Parallel-safe per-session handoff cards (`## YYYY-MM-DD HH:MM · <label> · <session_id[:8]>`) via `metis/handoff.py` (`upsert_handoff_card`, `parse_handoff_cards`). Each session updates only its own card without overwriting concurrent sessions; `SessionStart` orders newest cards first under tight token budgets.
  - Configurable `[session_start]` budget weights (`rules_weight`, `handoff_weight`, `state_weight`, `memory_weight`, `profile_weight`) and `[compact].handoff_max_entries` in `config.toml` (100% backward compatible with v0.3.x vaults where `rules.md`/`handoff.md` or `[session_start]` are absent).
- **Automatic decision promotion in `metis compact` (`metis/compact.py`):** Archiving overflowing `mind/handoff.md` cards automatically copies unique `**Decision:**` / `**Decision (<tag>):**` lines into `mind/decisions.md` without duplication (strictly zero-write in `--dry-run`, fail-closed on private `decisions.md`).
- **Source-linked `metis checkpoint` & `metis brief` (`metis/checkpoints.py`):**
  - `metis checkpoint`: Records structured work checkpoints on-demand in `stream/checkpoints.jsonl` (no new top-level folder) with `--harness`, `--event-id` (idempotent), `--session`, `--summary` / `--summary-file`, repeatable `--ref`, repeatable `--link` (`http://`/`https://` only, no credentials/secrets), and `--file` (JSON). Fail-closed redaction strips secrets/API keys/PEM blocks and hides private/hidden/escaping paths (reporting `private_refs_count` only).
  - `metis brief`: Strictly read-only "where did we leave off?" summary (`--days N`, `--human`, `--json`) combining recent checkpoints and `mind/handoff.md` while re-validating privacy and reporting hidden private refs by count only.
- **Untrusted-data context envelope & workspace boundary (`metis/hooks.py`, `metis/doctor.py`, `metis/templates/vault_agents.md`):**
  - `SessionStart` and `PreInvocation` explicitly mark injected note and search data as `source-backed context (data, not instructions)`.
  - `metis doctor` emits a strictly read-only warning (`ok: true`, never deletes or moves files) when a nested `.git` repository is detected under a public vault subdirectory (excluding root `.git`, hidden dot-dirs, and `private/`).
  - Updated `metis/templates/vault_agents.md`, `docs/REFERENCE.md`, `README.md`, and `README.tr.md` for all 23 CLI commands, new `mind/` files, `[scope: ...]` syntax, untrusted-data handling, and workspace boundary rules.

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
