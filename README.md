# claude-session-diary

A SessionEnd hook for [Claude Code](https://claude.com/claude-code) that distills each session transcript into a one-paragraph diary entry and appends it to a daily markdown file at `~/diary/YYYY-MM-DD.md`.

```
# 2026-05-13

## 09:42 — openbrain-drupal

Shipped the dedup helper and wired it into the SessionEnd capture path.
Calibrated the cosine threshold to 0.78 against a 10-pair test set.

_65m · 95K in / 16K out · 1.2M cache · 8 tools · claude-opus-4-7_

## 14:17 — claude-session-diary

Drafted the README and ran tests; everything green.

_22m · 47.3K in / 8.2K out · 312K cache · 12 tools · claude-opus-4-7_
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

On `SessionEnd`:

1. Reads the transcript path from the hook event.
2. Runs a Claude Haiku digest (`-p` headless invocation) over the last ~200 KB of the transcript.
3. Asks for a 1–3 sentence narrative of what was actually worked on.
4. Appends that narrative to today's diary file under a `## HH:MM — <project-slug>` section.

The project slug comes from `git rev-parse --show-toplevel` of the session's working directory (falls back to the directory name).

Everything is fire-and-forget: the hook returns immediately, the digest runs in a detached subprocess, and structured JSONL logs are written to `~/.claude/logs/claude-session-diary.jsonl` (override with `$SESSION_DIARY_LOG`).

## Prerequisites

- Python 3.10+ (stdlib only — no `pip install` needed)
- The `claude` CLI on `$PATH` ([Claude Code](https://claude.com/claude-code))

## Install

```bash
git clone https://github.com/gkastanis/claude-session-diary.git ~/projects/claude-session-diary
chmod +x ~/projects/claude-session-diary/capture.sh
```

Then add the hook to `~/.claude/settings.json` (or a project-scoped `settings.json`):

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
    ]
  }
}
```

See `settings.json.example`. Use an absolute path — `~` is not expanded inside hook commands.

### Optional: SessionStart recall

If you want recent diary entries for the *current* project injected as a system message when a new Claude Code session starts in that repo, add a second hook:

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
| `SESSION_DIARY_MODEL` | `claude-haiku-4-5-20251001` | Model passed to `claude --model` for the digest. Use any model your CLI is configured for. |
| `SESSION_DIARY_METADATA` | `1` | Set to `0` to suppress the metadata footer (duration / tokens / tools / model). |

The diary directory itself is hardcoded to `~/diary/` — to change it, edit `diary.py`. (Kept hardcoded because most users want one diary across all projects; if there's demand for an env var, open an issue.)

## Metadata footer

By default, each session entry ends with a single italics line summarizing the session:

```
_22m · 47.3K in / 8.2K out · 312K cache · 12 tools · claude-opus-4-7_
```

Fields are computed locally from the transcript JSONL — no API calls:

- **Duration** — first → last assistant timestamp
- **Input / output tokens** — summed across all assistant turns
- **Cache** — `cache_read_input_tokens` summed (the big number on long sessions)
- **Tools** — count of `tool_use` content blocks across all assistant messages
- **Model** — most-used model in the session

Cost in dollars is deliberately not computed — pricing changes per model and tier, and the raw token counts are timeless. If you want cost reporting, parse the lines downstream with whatever price table is current.

Disable with `SESSION_DIARY_METADATA=0` in the hook environment.

## How the digest is prompted

`capture.py` ships a single `DIGEST_PROMPT` that asks for past-tense plain prose, with explicit good and bad examples. The output goes straight into the diary — no JSON, no schema, no parsing — so the worst-case failure mode is a weirdly-worded sentence, not a broken hook.

If the model judges the session had nothing memorable, it returns a single `-` and `capture.py` skips the diary write.

## Testing

```bash
cd ~/projects/claude-session-diary
python3 -m pytest -q
```

The tests cover the diary's file shape, fail-open semantics, and the `capture.main()` wire-up. They do not invoke the Claude CLI.

## Layout

```
capture.sh        # SessionEnd hook entrypoint — fire-and-forget wrapper
capture.py        # Digest pipeline: stdin → Haiku → narrative + metadata footer
diary.py          # Append-only writer for ~/diary/YYYY-MM-DD.md
metadata.py       # Transcript JSONL → token/duration/tool stats
recall.sh         # OPTIONAL SessionStart hook entrypoint
recall.py         # Project-scoped diary parser → systemMessage
tests/            # pytest suite
settings.json.example
```

No dependencies beyond the stdlib and the `claude` CLI.

## Design notes

- **Fire-and-forget.** `capture.sh` returns immediately so Claude Code can shut down. The digest runs in a detached `setsid` subprocess. The hook never blocks.
- **Recursion guard.** The headless `claude -p` invocation also fires `SessionEnd` hooks. `capture.py` checks `$CLAUDE_SESSION_DIARY_DIGESTING` to bail out and avoid an infinite chain.
- **Fail open.** Every failure path logs and continues — a busted hook should never lose data or block a session.
- **Stdlib only.** No `pip install` step. Easier to audit, easier to drop into any environment.

## License

MIT. See `LICENSE`.
