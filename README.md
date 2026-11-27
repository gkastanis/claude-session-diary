# claude-session-diary

A SessionEnd and PreCompact hook for [Claude Code](https://claude.com/claude-code) that distills each session transcript into a one-paragraph diary entry and appends it to a daily markdown file at `~/diary/YYYY-MM-DD.md`.

```
# 2026-05-13

## 09:42 — openbrain-drupal

Shipped the dedup helper and wired it into the SessionEnd capture path.
Calibrated the cosine threshold to 0.78 against a 10-pair test set.

_65m · 95K in / 16K out · 1.2M cache · 8 tools · claude-opus-4-7 · session 3f2c9a1e-5b7d-4e8a-9c10-2d4f6b8a0c12_

## 14:17 — claude-session-diary

Drafted the README and ran tests; everything green.

_22m · 47.3K in / 8.2K out · 312K cache · 12 tools · claude-opus-4-7 · session 8e1b4d27-0a6c-4f39-b5e2-7c9d1a3f6b48_
```

## Why

Claude Code sessions are ephemeral. The transcript files are huge and not optimized for "what was I working on yesterday?". A short prose summary, written per session into a daily file, gives you a human-readable trail that pairs well with `git log` for code changes and with whatever AI memory system you use for facts.

The base install is write-only. An **optional** SessionStart recall hook surfaces recent entries for the current project at the start of new sessions (see `recall.sh` below). The diary text is plain markdown; if you want a richer recall layer, route it into Obsidian, a vector DB, or anything else.

## Scope

| | Storage | Recall |
|---|---|---|
| **Where** | `~/diary/YYYY-MM-DD.md` — one file per day, **all projects mixed** | `recall.sh` injects only the **current project's** recent entries |
| **Why** | One chronological journal you can flip through like Obsidian or a notebook | At session start you care about *this* repo's context, not yesterday's unrelated work |

Each section in the diary file is tagged `## HH:MM — <project-slug>`, so the same file is human-friendly to read top-to-bottom and machine-filterable for project-scoped recall.

## What it does

On `SessionEnd` (and, if you add the optional hook, on `PreCompact`):

1. Reads the transcript path from the hook event.
2. Condenses the transcript to the conversation, one line per tool call, and failed tool results. Tool output, thinking and harness reminders are left out.
3. Runs a Claude Haiku digest over it (a bare headless `claude -p` call: no settings, MCP servers, tools or slash commands).
4. Asks for a 1-3 sentence narrative of what was actually worked on.
5. Appends that narrative to today's diary file under a `## HH:MM — <project-slug>` section. Entries written at `PreCompact` get the slug `<project-slug> (before compact)`.

One session can be digested several times: once per compaction, then at session end. Each digest reads only the part of the transcript written since the previous one, and gets the earlier entries of the session as context, so the entries build on each other instead of repeating. The byte offset and the last few entries are kept per session in `~/.local/state/claude-session-diary/<session-id>.json`.

The project slug comes from `git rev-parse --show-toplevel` of the session's working directory (falls back to the directory name).

Everything is fire-and-forget: the hook returns immediately, the digest runs in a detached subprocess, and structured JSONL logs are written to `~/.claude/logs/claude-session-diary.jsonl` (override with `$SESSION_DIARY_LOG`).

## Prerequisites

- Python 3.10+ (stdlib only — no `pip install` needed)
- The `claude` CLI on `$PATH` ([Claude Code](https://claude.com/claude-code))
- Linux or macOS (the hooks are bash scripts; `setsid` is used when present)

## Install

```bash
git clone https://github.com/gkastanis/claude-session-diary.git ~/projects/claude-session-diary
chmod +x ~/projects/claude-session-diary/capture.sh
```

Then add the hooks to `~/.claude/settings.json` (or a project-scoped `settings.json`). `PreCompact` is optional but recommended: without it, a long session that compacts several times is summarized only from what is left at the end.

```json
{
  "hooks": {
    "SessionEnd": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/projects/claude-session-diary/capture.sh"
          }
        ]
      }
    ],
    "PreCompact": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/projects/claude-session-diary/capture.sh"
          }
        ]
      }
    ]
  }
}
```

See `settings.json.example`. Use an absolute path — `~` is not expanded inside hook commands.

### Optional: SessionStart recall

If you want recent diary entries for the *current* project added to the model's context (as `additionalContext`) when a new Claude Code session starts in that repo, add a second hook:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/projects/claude-session-diary/recall.sh"
          }
        ]
      }
    ]
  }
}
```

The base install works fine without this. Recall is purely a convenience layer for "remind me what I was doing in this repo last week." Tune with:

| Var | Default | Purpose |
|-----|---------|---------|
| `SESSION_DIARY_LOOKBACK_DAYS` | `30` | How far back to scan diary files. |
| `SESSION_DIARY_RECALL_LIMIT` | `5` | Max entries surfaced per session. |

### Verifying

End a Claude Code session normally. After a few seconds, `~/diary/$(date +%F).md` should contain your first entry. If nothing shows up, check the log:

```bash
tail -n 20 ~/.claude/logs/claude-session-diary.jsonl
```

## Configuration

Environment variables (all optional):

| Var | Default | Purpose |
|-----|---------|---------|
| `SESSION_DIARY_LOG` | `~/.claude/logs/claude-session-diary.jsonl` | Where structured hook logs are written. |
| `SESSION_DIARY_MODEL` | `claude-haiku-5-5` | Model passed to `claude --model` for the digest. Use any model your CLI is configured for. |
| `SESSION_DIARY_METADATA` | `1` | Set to `0` to suppress the metadata footer (duration / tokens / tools / model). |
| `SESSION_DIARY_STATE_DIR` | `~/.local/state/claude-session-diary` | Where per-session digest state (byte offset, last entries) is kept. |

The diary directory itself is hardcoded to `~/diary/` — to change it, edit `diary.py`. (Kept hardcoded because most users want one diary across all projects; if there's demand for an env var, open an issue.)

## Metadata footer

By default, each session entry ends with a single italics line summarizing the session:

```
_22m · 47.3K in / 8.2K out · 312K cache · 12 tools · claude-opus-4-7 · session 8e1b4d27-0a6c-4f39-b5e2-7c9d1a3f6b48_
```

Fields are computed locally from the transcript JSONL — no API calls:

- **Duration** — first → last assistant timestamp
- **Input / output tokens** — summed across all assistant responses, once per response (Claude Code stores one response as several transcript records that repeat the same usage)
- **Cache** — `cache_read_input_tokens` summed (the big number on long sessions)
- **Tools** — count of `tool_use` content blocks across all assistant messages
- **Model** — most-used model in the session
- **Session** — the session id, which names the transcript. Find it with `ls ~/.claude/projects/*/<session-id>.jsonl`, or resume the session with `claude --resume <session-id>`.

When a session is digested in stretches (see PreCompact above), each entry's footer covers only its own stretch, so the footers of one session add up.

Cost in dollars is deliberately not computed — pricing changes per model and tier, and the raw token counts are timeless. If you want cost reporting, parse the lines downstream with whatever price table is current.

Disable with `SESSION_DIARY_METADATA=0` in the hook environment. The session id is still written on its own line.

## Use with Obsidian

The diary output maps cleanly onto Andrej Karpathy's [`llm-wiki` pattern](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) (April 2026):

> *"Obsidian is the IDE; the LLM is the programmer; the wiki is the codebase."*

Karpathy's setup has three layers: `raw/` (sources), `journal/` (dated daily entries), and `wiki/` (LLM-synthesized cross-referenced pages). **This tool produces the `journal/` layer.** Whether you stop there or layer on synthesis is up to you.

### Tier 0 — Point a vault at `~/diary/` (zero config)

The diary is plain Markdown. Open Obsidian → *Open folder as vault* → choose `~/diary`. Done. You get rendered headings, dark mode, mobile sync (via Obsidian Sync or Syncthing), full-text search across all your sessions, and the section structure (`## HH:MM — <project>`) groups naturally.

This is the cheapest, highest-value integration. The other tiers are optional.

### Tier 1 — Dataview queries (opt-in frontmatter)

The default metadata footer is a single italics line, which is human-readable but not Dataview-queryable. If you want `TABLE` views filtered by project / date / token spend, you'd need YAML frontmatter per session. **Not built into this tool** — open an issue if you want it as an opt-in mode and we'll add a `SESSION_DIARY_FORMAT=dataview` switch.

### Tier 2 — Let Claude Code query the vault during sessions

The recall hook (`recall.sh`) already surfaces recent diary entries for the current project at SessionStart. For richer in-session recall — "what did I do on auth last month?" answered mid-conversation — install [obsidian-claude-code-mcp](https://github.com/iansinnott/obsidian-claude-code-mcp). It exposes your vault to Claude Code as an MCP server, so the agent can `Read` and search any note (including diary entries) on demand.

### Tier 3 — The `wiki/` synthesis layer

The "compounding" half of Karpathy's pattern: an agent reads your `journal/` periodically and writes synthesized pages to a `wiki/` folder — one per project, plus theme pages that link across projects. Each new diary entry makes the wiki denser. This is out of scope for this tool, but runnable scaffolds exist: [NicholasSpisak/second-brain](https://github.com/NicholasSpisak/second-brain), [Ar9av/obsidian-wiki](https://github.com/Ar9av/obsidian-wiki).

## How the digest is prompted

`capture.py` ships a single `DIGEST_PROMPT` that asks for past-tense plain prose, with explicit good and bad examples. The output goes straight into the diary — no JSON, no schema, no parsing — so the worst-case failure mode is a weirdly-worded sentence, not a broken hook.

If the model judges the session had nothing memorable, it returns a single `-` and the entry holds only the metadata footer (or nothing, with the footer disabled).

If the digest call fails at `PreCompact`, nothing is written and the state is not advanced, so the next digest of the session covers that stretch. At `SessionEnd` there is no later digest, so the footer is written alone.

## Testing

```bash
cd ~/projects/claude-session-diary
python3 -m pytest -q
```

The tests cover the diary's file shape, fail-open semantics, and the `capture.main()` wire-up. They do not invoke the Claude CLI.

## Layout

```
capture.sh        # SessionEnd/PreCompact hook entrypoint — fire-and-forget wrapper
capture.py        # Digest pipeline: stdin → Haiku → narrative + metadata footer
diary.py          # Append-only writer for ~/diary/YYYY-MM-DD.md
metadata.py       # Transcript JSONL → token/duration/tool stats
recall.sh         # OPTIONAL SessionStart hook entrypoint
recall.py         # Project-scoped diary parser → additionalContext
tests/            # pytest suite
settings.json.example
```

No dependencies beyond the stdlib and the `claude` CLI.

## Design notes

- **Fire-and-forget.** `capture.sh` returns immediately so Claude Code can shut down. The digest runs in a detached subprocess (`setsid` where available). The hook never blocks.
- **Recursion guard.** The digest runs `claude -p` with `--setting-sources ""`, so your hooks are not loaded for it. As a second line of defence, `capture.py` also checks `$CLAUDE_SESSION_DIARY_DIGESTING` and bails out, so a nested call can never start an infinite chain.
- **Fail open.** Every failure path logs and continues — a busted hook should never lose data or block a session.
- **Private by default.** The hooks run with `umask 077`, so new diary files, state files and logs are readable only by you. Existing files keep their permissions. State files of sessions untouched for 30 days are deleted.
- **Parallel sessions.** Each append to the day's file holds a lock, so sessions ending at the same time cannot both write the day header or interleave.
- **Stdlib only.** No `pip install` step. Easier to audit, easier to drop into any environment.

## License

MIT. See `LICENSE`.
