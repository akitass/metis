<div align="right"><strong>English</strong> · <a href="README.tr.md">Türkçe</a></div>

# Metis

[![CI](https://github.com/akitass/metis/actions/workflows/ci.yml/badge.svg)](https://github.com/akitass/metis/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Zero Dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)
![License: MIT](https://img.shields.io/badge/license-MIT-lightgrey)

**Your AI agents forget everything the moment a chat ends.**

Metis gives Claude Code, Codex, Antigravity, and Hermes a shared, local-first memory built on plain Markdown — right on top of your Obsidian vault.

No cloud service. No vector database. No lock-in. Just your notes, a fast local search index kept outside your vault, and strict privacy rules that agents cannot bypass.

---

## Why Metis?

- **Your vault stays yours.** Metis lives as a separate CLI tool, never dumping dozens of scripts into your Obsidian folders. It adapts to your existing folder layout via `config.toml`.
- **One memory across all your AI tools.** Switch from Claude Code to Codex, Antigravity, or Hermes — they all read and update the same local brain.
- **Private really means private.** Anything inside `private/` or marked `visibility: private` is never indexed, never searched, and never injected into prompts.
- **Agents propose, you decide.** Agents cannot silently rewrite your core profile or past decisions. They queue changes in `proposals.md`, and you approve or reject them.
- **Zero dependencies.** Pure Python 3.11+ standard library and SQLite FTS5. Installs in seconds and runs offline.

---

## Install with your AI Agent

Paste this into Claude Code, Codex, Antigravity, or Hermes:

> Install Metis from https://github.com/akitass/metis into my Obsidian vault. Follow the agent install instructions in the README, show me a dry-run preview first, and verify with `metis doctor --strict`.

<details>
<summary>Instructions for AI agents</summary>

1. **Never clone this repo inside the user's Obsidian vault.** Install it as a CLI package (`pipx install git+https://github.com/akitass/metis.git`, `uv tool install git+https://github.com/akitass/metis.git`, or `pip install git+https://github.com/akitass/metis.git`).
2. **Always use `--non-interactive`** so setup never blocks on terminal input.
3. **Preview first** if the user already has a vault:
   `metis init --vault <path> --adopt --dry-run --non-interactive --adapter <client>`
   Show the preview and ask for confirmation before running without `--dry-run`. (For a brand-new vault, omit `--adopt`.)
4. **Verify** with `metis doctor --vault <path> --strict --json` and make sure `"ok"` is `true`.
5. **Sandboxed installs:** If the sandbox blocks writing `search.db` outside the vault during `init`/`setup`, Metis logs a non-fatal warning and auto-builds the index on the next `SessionStart` hook (or when the user runs `metis index --vault <path>` from their terminal).

</details>

---

## Manual Quickstart (60 seconds)

```bash
pipx install git+https://github.com/akitass/metis.git
```

(Or use `uv tool install git+https://github.com/akitass/metis.git` / `pip install git+https://github.com/akitass/metis.git`.)

Starting fresh:

```bash
metis init --vault ~/my-vault
```

Already have an Obsidian vault? Preview without touching a single file first:

```bash
metis init --vault ~/my-obsidian-vault --adopt --dry-run
metis init --vault ~/my-obsidian-vault --adopt
```

Check that everything is healthy:

```bash
metis doctor --vault ~/my-vault --strict
```

---

## How it works day to day

1. **Session opens:** Your AI client automatically receives your core context (who you are, active threads, key decisions) within a strict token budget.
2. **Every prompt:** Metis searches your vault's local SQLite FTS5 index and injects only the relevant public notes — silently returning nothing if a query hits private notes.
3. **Between sessions:** `metis maintain` refreshes the index, archives older entries without deleting a single line (`compact`), and shows pending proposals waiting for your approval.

---

## Supported Clients

| Client | What Metis sets up |
| --- | --- |
| Claude Code | `.claude/settings.json` hooks (`SessionStart`, `UserPromptSubmit`, `Stop`) |
| Codex | `.codex/hooks.json` + `.codex/config.toml` (`[features] hooks = true`) |
| Antigravity | `.agents/hooks.json` (`SessionStart`, `PreInvocation`, `Stop`) |
| Hermes | `.hermes/skills/metis-memory/SKILL.md` + `.hermes/hooks/metis-memory/` |

Need another client? All adapters live in thin, self-contained modules under `metis/adapters/`.

---

## Essential Commands

| Command | What it does |
| --- | --- |
| `metis init [--adopt]` | Create a new vault or safely adopt an existing Obsidian vault |
| `metis setup --adapter <name>` | Wire hooks for `claude`, `codex`, `antigravity`, `hermes`, or `all` |
| `metis search "<query>" [--also "<alt>"]` | Search public notes (including `kind: person` `aliases`) via SQLite FTS5 with optional cross-language merge |
| `metis proposals add \| list \| approve \| reject` | Queue (with optional `--quote`), review, approve, or permanently reject protected-file updates |
| `metis learn add \| list \| dismiss` | Stage tentative learning candidates in `stream/learnings.jsonl` before promoting to `wiki/` |
| `metis checkpoint` / `metis brief` | Record source-linked work checkpoints (`stream/checkpoints.jsonl` + daily `stream/YYYY-MM-DD.md`; reminded once on `Stop` after uncheckpointed edits by default via `[hooks].require_checkpoint_on_edit = true`) and summarize recent work, handoffs, and open tasks |
| `metis task create\|update\|list\|show` | Manage Markdown tasks under `tasks/` with revision optimistic locking and optional strict evidence checks |
| `metis verify` | Read-only memory accuracy audit (broken refs in `mind/` & `tasks/`, closed-task drift, stale `handoff.md`/`state.md`) |
| `metis maintain` | Run index refresh + lossless compact + read-only health check |
| `metis schedule --format hermes\|cron\|windows\|launchd` | Print a ready-to-copy maintenance schedule (never touches OS schedulers) |
| `metis doctor --strict` | Read-only audit of config, hooks, privacy boundaries, and index health |

For all 32 commands, `config.toml` options, safe `sha256` note editing, and architecture details, see [docs/REFERENCE.md](docs/REFERENCE.md). Migrating existing memory from ChatGPT, Claude, or Gemini? See [docs/MIGRATION.md](docs/MIGRATION.md).

---

## Inspirations

Built on ideas from Andrej Karpathy's LLM Wiki workflow and the local-first Markdown ecosystem — designed to stay minimal, transparent, and readable years from now.

## Contributing & License

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).
Released under the [MIT License](LICENSE).
