<div align="right"><strong>English</strong> · <a href="README.tr.md">Türkçe</a></div>

# Metis

> **Status:** Metis is stable. Active development has stopped with v1.0.0.

![Metis: shared local Markdown memory across AI agents](docs/assets/banner.png)

**One local Markdown memory shared across every AI agent you use.**

Metis is a standalone, zero-dependency CLI that sits beside your Obsidian vault and gives Claude Code, Codex, Google Antigravity, and Hermes a shared local memory. Your notes stay plain Markdown, your search index stays outside your vault, and nothing leaves your machine on Metis's behalf.

**[Setup](#setup)** · [Releases](https://github.com/akitass/metis/releases/latest) · [Command reference](docs/REFERENCE.md) · [Migration guide](docs/MIGRATION.md)

macOS · Windows · Linux &nbsp;|&nbsp; Python 3.11+ &nbsp;|&nbsp; Zero dependencies &nbsp;|&nbsp; [MIT License](LICENSE)

---

## Four boundaries

1. **Engine stays outside your vault.** Metis installs as an external CLI rather than dumping scripts into your notes folder. It adapts to your existing directory layout via `config.toml` and stores its SQLite FTS5 index outside the vault.
2. **Strict privacy boundary.** Anything inside `private/` or marked `visibility: private` is excluded from indexing, hooks, search results, and summaries.
3. **Human-gated core memory.** Protected files (such as `mind/profile.md`) cannot be overwritten silently by an agent — edits queue in `mind/proposals.md` until you approve or reject them.
4. **Deliberate memory, verified on stop.** Raw per-turn chat logging is off by default (`stream_trace = false`) so noisy chatter never pollutes search. Instead, sessions leave handoff cards, tasks, wiki notes, and source-linked checkpoints — enforced by a one-time `Stop` hook reminder whenever vault files were edited without a checkpoint.

## How a session flows

```mermaid
flowchart LR
    Start["SessionStart<br/>(rules, state, handoff)"] --> Vault["Plain Markdown Vault<br/>(mind/, wiki/, tasks/)"]
    Prompt["Every Prompt<br/>(relevant public snippets)"] --> Index["Out-of-Vault FTS5<br/>(private/ excluded)"]
    Index --> Vault
    Vault --> Stop["Edit & Stop<br/>(proposals + checkpoint gate)"]
```

Two safety nets cover sessions that never reach a clean stop. Before Claude Code compacts its context, `metis hook pre-compact` reminds the agent to save its handoff card and a checkpoint. If a previous session crashed or was closed mid-turn without either, the next `SessionStart` shows a one-time `- Recovery notice:` line. The session ledger behind it lives outside the vault.

<a id="setup"></a>
## Setup

**Requirements:** Python **3.11+** and a supported AI client. No cloud account, API key, vector database, or third-party Python package is required. Obsidian is optional.

### Option A — Let your AI agent set it up

Open your vault folder in your AI client (an empty folder, an existing Obsidian vault, or a vault that already runs Metis) and paste one sentence:

```text
Read https://raw.githubusercontent.com/akitass/metis/main/INSTALL.md and set up (or upgrade) my Metis vault in this folder.
```

[`INSTALL.md`](INSTALL.md) is a deterministic protocol for agents: it checks Python 3.11+, installs Metis, detects whether the folder is empty, an Obsidian vault (`metis init --adopt`), or an existing Metis vault (`metis upgrade`), shows a dry-run preview before writing, asks at most 3 onboarding questions in your language when your profile is empty, and finishes with `metis doctor --strict` and a setup receipt.

<details>
<summary><strong>Instructions for AI agents</strong></summary>

1. **Never clone this repo inside the user's Obsidian vault.** Install it as a CLI package (`pipx install git+https://github.com/akitass/metis.git`, `uv tool install git+https://github.com/akitass/metis.git`, or `pip install git+https://github.com/akitass/metis.git`).
2. **Always pass `--non-interactive`** so setup never blocks waiting for terminal input.
3. **Preview first** when adopting an existing vault:
   `metis init --vault <path> --adopt --dry-run --non-interactive --adapter <client>`
   Show the preview and wait for confirmation before running without `--dry-run`. (Omit `--adopt` for a fresh vault.) For a vault that already has a Metis `config.toml`, use `metis upgrade --vault <path> --dry-run` instead, then run it without `--dry-run`.
4. **Verify** with `metis doctor --vault <path> --strict --json` and confirm `"ok"` is `true`.
5. **Sandboxed environments:** If a sandbox blocks writing `search.sqlite3` outside the vault during `init`/`setup`, Metis logs a non-fatal warning and auto-builds the index on the next `SessionStart` hook (or when the user runs `metis index --vault <path>`).

</details>

### Option B — Terminal CLI install

```bash
pipx install git+https://github.com/akitass/metis.git
```

(Or use `uv tool install git+https://github.com/akitass/metis.git` / `pip install git+https://github.com/akitass/metis.git`.)

Initialize a fresh vault or safely adopt an existing Obsidian vault (preview first without touching any file):

```bash
# Fresh vault
metis init --vault ~/my-vault

# Existing Obsidian vault
metis init --vault ~/my-obsidian-vault --adopt --dry-run
metis init --vault ~/my-obsidian-vault --adopt

# Verify config, hooks, privacy boundaries, and index health
metis doctor --vault ~/my-vault --strict
```

## Verify it works

Run these quick checks in your client right after setup to see each boundary in action:

- **Approval gate:** *"Ask me 3 short questions about how I work and queue the answers for my profile."* → Confirm the suggestion lands in `mind/proposals.md` instead of overwriting `mind/profile.md`.
- **Privacy boundary:** *"Write a random test code inside `private/check.md`."* Then open a new chat and ask for that code → Confirm search returns nothing.
- **Cross-session recall:** *"We chose SQLite over Postgres for the local prototype. Record that decision."* Then ask in a new chat why SQLite was chosen and check the cited note.
- **Checkpoint on stop:** Edit or create any public note and finish the turn → Confirm the `Stop` hook enforces a source-linked checkpoint under `stream/`.

## Supported clients

| Client | What Metis configures | After setup |
| --- | --- | --- |
| **Claude Code** | `.claude/settings.json` (`SessionStart`, `UserPromptSubmit`, `PreCompact`, `Stop`) | Open a new session in the vault folder |
| **Codex** | `.codex/hooks.json` + `.codex/config.toml` (`[features] hooks = true`) | Review hooks via `/hooks` and open a new session |
| **Google Antigravity** | `.agents/hooks.json` (`SessionStart`, `PreInvocation`, `Stop`) | Open the vault as a workspace and start a new chat |
| **Hermes Agent** | `.hermes/skills/metis-memory/SKILL.md` + `.hermes/hooks/metis-memory/` | Enable the hook/skill in your Hermes profile |

Need another client? Adapters are thin, self-contained modules under `metis/adapters/`.

## External code repositories

Your code repositories live outside the vault, so agents working there normally never see your rules or project context. `metis bridge` installs lightweight hooks into a repo that pull a lean, project-scoped packet from your vault.

```bash
metis bridge install ~/code/my-app --project my-app --vault ~/my-vault --adapter claude
metis bridge list --vault ~/my-vault
metis bridge remove ~/code/my-app --vault ~/my-vault
```

- **What the session receives:** global and `[scope: my-app]` rules, your public profile, the project summary note, open public tasks for the project, and the latest public checkpoint that mentions it.
- **Stop never blocks for repo edits:** the checkpoint gate only fires for edits to files inside the vault.
- **Non-destructive:** install and remove touch only Metis's own `--bridged` hook entries; your other hooks and settings are preserved, and re-installing is safe. No daemon, no symlinks, and no vault content is copied into the repo.
- **Refreshing after an update:** `metis upgrade` only writes to the vault. For each bridge with an outdated hook command it prints the `metis bridge install ...` command to re-run.
- **Keep hook files out of version control:** they contain machine-specific absolute paths, so add them to `.gitignore` or `.git/info/exclude`.

## Updating & maintenance

Upgrade Metis using whichever package manager you installed it with, then refresh your vault hooks if needed:

```bash
pipx upgrade metis                                                # if installed with pipx
uv tool upgrade metis                                             # if installed with uv
pip install --upgrade git+https://github.com/akitass/metis.git    # if installed with pip

metis --version                                                   # verify installed version
metis upgrade --vault ~/my-vault --dry-run                        # preview the vault upgrade (writes nothing)
metis upgrade --vault ~/my-vault                                  # apply it
```

`metis upgrade` brings an existing vault up to the installed version without touching your notes:

- **`config.toml`:** adds only missing keys (with their current effective values and a short comment). Your existing settings and comments stay byte-for-byte; a missing `config.toml` is generated from your folder layout.
- **Hooks:** refreshes Metis entries for the clients already installed in the vault (for example adding Claude Code's `PreCompact`), keeps the Python command they already use, and preserves every non-Metis hook. Add `--adapter <client>` to install another client.
- **`AGENTS.md` / `CLAUDE.md`:** never overwritten by default; the report only says whether a template update is available. With `--refresh-guides`, the previous files are first archived as `<archive>/guides-backup-<timestamp>/AGENTS.md.bak` / `CLAUDE.md.bak`, which stay out of search and health checks.
- **Index & health:** syncs the out-of-vault search index and prints a `metis doctor` summary.

User notes are never overwritten when upgrading. For routine health checks and lossless archiving:

```bash
metis brief            # Recent checkpoints, active handoffs, and open tasks
metis proposals list   # Review pending edits to protected files
metis distill prepare --review  # Memory review packet: new activity + learnings vs. memory/rules/state
metis maintain         # Refresh FTS5 index + lossless archive compact + health check
metis verify           # Read-only audit for broken links, task drift, and stale memory
metis doctor --strict  # Full config, hooks, privacy, and index check
```

Older entries from `mind/handoff.md`, `mind/state.md`, and `stream/` move losslessly into `mind/archive/` — Metis never deletes your notes.

### Multiple devices

If you sync a vault between devices with Git (for example a laptop and a home server running Hermes Agent), enable per-device stream files so two machines never append to the same file:

```toml
[hooks]
shard_stream_by_device = true
```

New checkpoints, learnings, and daily logs then go to files suffixed with the device name (`METIS_DEVICE_ID` or the hostname). Readers always merge every shard, so switching it on is safe for existing vaults.

## Privacy, cost & migration

- **Local files vs. model providers:** Notes remain plain Markdown in your vault and the SQLite FTS5 index stays on your disk outside the vault. Selected public context is injected into your AI client, which sends prompts to its model provider under that provider's terms. `private/` and `visibility: private` control Metis's indexing, hooks, search, and summaries; they are not an OS-level sandbox if an agent has raw filesystem access to the folder.
- **Zero extra cost, zero daemon:** Metis makes no network calls, requires no API keys, and runs no always-on background service. Hooks only execute briefly at session start, prompt submission, and stop. You can still opt into per-turn tracing anytime (`stream_trace = true` in `config.toml`).
- **Migrating existing AI memory:** Bringing context from ChatGPT, Claude, or Gemini? Run `metis migrate-prompt --source chatgpt` (or `claude`, `gemini`, `generic`). It prints two copy-paste prompts and writes nothing: the first asks the web chat to export what it knows about you with every item labeled `[DIRECT_STATEMENT]` or `[INFERENCE]`; the second tells your vault agent to queue profile and decision items as proposals for your approval, drop unconfirmed inferences, and add only verified technical facts to `mind/memory.md`. See [docs/MIGRATION.md](docs/MIGRATION.md).

## Reference & license

| Topic | Link |
| --- | --- |
| All 38 CLI commands, `config.toml`, and safe `sha256` editing | [docs/REFERENCE.md](docs/REFERENCE.md) |
| Migrating from ChatGPT, Claude, or Gemini | [docs/MIGRATION.md](docs/MIGRATION.md) |
| Agent install & upgrade protocol | [INSTALL.md](INSTALL.md) |
| Release history | [CHANGELOG.md](CHANGELOG.md) |
| Contributing & bug reports | [CONTRIBUTING.md](CONTRIBUTING.md) · [Issues](https://github.com/akitass/metis/issues) |

Inspired by Andrej Karpathy's LLM Wiki workflow and the local-first Markdown ecosystem. Released under the [MIT License](LICENSE).
