# claude-session-diary

Hooks for [Claude Code](https://claude.com/claude-code) that write a short diary entry after each coding session to `~/diary/YYYY-MM-DD.md`, plus a `diary` command for tracking unfinished work and recurring tool errors.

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

## What you get

- **Daily diary:** When a session ends (or compacts), a 1 to 3 sentence past-tense summary and a stats line (duration, token counts, tool calls, model, session ID) are appended to `~/diary/YYYY-MM-DD.md`. All projects go into one daily markdown file you can scan top to bottom or open in Obsidian.
- **Recall at session start (optional):** A `SessionStart` hook gives Claude your recent diary entries and unfinished git work for the current repository, so a new session starts with context from the last one.
- **Radar for unfinished work:** The capture hook keeps a local log of what each session did (git actions, branches, edited files). Running `./diary radar` lists uncommitted changes, unpushed commits, and unmerged branches across your repositories, along with the session that left each one.
- **Friction report and hints (optional):** `./diary friction` ranks tool errors that keep returning across sessions. You can attach a short note to any recurring error, and an optional hook shows that note to Claude the next time the same error occurs. This works only for commands that ran and failed: Claude Code does not run the hook for refused or rejected calls (classifier refusals, guard blocks, invalid tool calls), so notes on those show only in the report.
- **Pull from another machine:** `./diary pull` copies transcripts from your other machines over SSH and `rsync`, then runs them through the same diary pipeline.

## Requirements and install

You need:

- Python 3.10+ (standard library only, no `pip install` needed)
- The `claude` CLI on `$PATH` ([Claude Code](https://claude.com/claude-code))
- Linux or macOS (`setsid` is used when present; `rsync` and SSH are needed for `diary pull`)

1. Clone the repository and make the capture hook executable:

```bash
git clone https://github.com/gkastanis/claude-session-diary.git ~/projects/claude-session-diary
chmod +x ~/projects/claude-session-diary/capture.sh
```

2. Add the hooks to `~/.claude/settings.json` (or a project-scoped `settings.json`). `PreCompact` is optional, though recommended: without it, a long session that compacts several times is summarized only from what remains at the end. Use absolute paths (`~` is not expanded inside hook commands).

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

See `settings.json.example` for the optional `SessionStart` (`recall.sh`), `PostToolUseFailure` (`hint.sh`) and `PostToolUse` on `EnterWorktree` (`worktree_notes.sh`) hooks. The last one shows your notes on worktree guard refusals up front; see [worktree guard notes](docs/reference.md#worktree-guard-notes).

3. Verify the install by ending a Claude Code session normally. After a few seconds, `~/diary/$(date +%F).md` should contain your first entry. If nothing shows up, check the log:

```bash
tail -n 20 ~/.claude/logs/claude-session-diary.jsonl
```

## Everyday use

Run `./diary` from the checkout (or symlink it onto your `PATH`):

```bash
./diary radar                    # Unfinished work across known repos (last 30 days)
./diary radar --json             # JSON output for scripts
./diary radar --repo <name>       # Filter by repo name (paths also work)
./diary dismiss <id>             # Hide a radar item until its git state changes
./diary friction                 # Recurring tool errors (last 30 days), ranked by sessions
./diary friction show <sig>      # Full error text, occurrences, and notes for one error
./diary friction note <sig> "Read the file before editing."  # Add a hint note for an error
./diary backfill                 # Import existing transcripts into the local session log
./diary pull --host example-host # Pull idle sessions from another machine into your diary
```

## Settings

All settings are optional environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `SESSION_DIARY_MODEL` | `claude-haiku-5-5` | Model passed to `claude --model` for the summary. |
| `SESSION_DIARY_METADATA` | `1` | Set to `0` to hide the duration, token, tool, and model footer. |
| `SESSION_DIARY_LOOKBACK_DAYS` | `30` | How many days back session-start recall scans. |
| `SESSION_DIARY_RECALL_LIMIT` | `5` | Max past diary entries added at session start. |
| `SESSION_DIARY_LEDGER` | `1` | Set to `0` to turn off the archive, local session log, radar, friction report, and hints (diary summaries still run). |

The diary directory is hardcoded to `~/diary/`. See [Environment variables](docs/reference.md#environment-variables) for all settings and [How capture and summaries work](docs/reference.md#how-capture-and-summaries-work) if you want to move the diary directory.

## Privacy and cost

- **Where files are stored:** Daily entries go to `~/diary/YYYY-MM-DD.md`. Per-session state and the local SQLite log of what each session did live in `~/.local/state/claude-session-diary/`. Compressed copies of transcripts live in `~/.local/share/claude-session-diary/archive/`. Hook logs go to `~/.claude/logs/claude-session-diary.jsonl`. Hooks run with `umask 077`, so new files are readable only by you (`0600` files, `0700` new directories).
- **Model usage:** Each summary runs one small headless `claude -p` call (default `claude-haiku-5-5`) through your local Claude Code setup, with no settings, MCP servers, tools, or slash commands loaded, and with tool output and thinking stripped out. Metadata counts, archiving, radar, friction reports, and hints run locally with no model calls.
- **What never leaves the machine:** The local SQLite log, archived transcripts, radar checks, and friction reports stay on your machine. Only the condensed transcript text is sent to Claude to write the summary. With `diary pull`, transcripts move directly over SSH between your own machines.

## Reference

Full technical documentation lives in [docs/reference.md](docs/reference.md):

- [How capture and summaries work](docs/reference.md#how-capture-and-summaries-work): compaction stretches, metadata footer, digest prompting
- [Set up recall at session start](docs/reference.md#set-up-recall-at-session-start): `recall.sh` hook setup and startup timing
- [Track unfinished work with the ledger and radar](docs/reference.md#track-unfinished-work-with-the-ledger-and-radar): radar rules, cache, dismissals, extraction, redaction
- [Understand the friction report and hints](docs/reference.md#understand-the-friction-report-and-hints): error categories, signatures, recoveries, `hint.sh`
- [Pull sessions from another machine](docs/reference.md#pull-sessions-from-another-machine): seeding, cron, retries, exit codes, permissions
- [Use with Obsidian](docs/reference.md#use-with-obsidian): vault setup and optional synthesis layers
- [Commands and options](docs/reference.md#commands-and-options), [Environment variables](docs/reference.md#environment-variables), and [File locations](docs/reference.md#file-locations)
- [Design notes, testing, and layout](docs/reference.md#design-notes-testing-and-layout)

## Testing

Run `python3 -m pytest -q` from the checkout (requires only Python and git; never calls `claude` or touches your real diary, state, or archive directories).

## License

MIT. See `LICENSE`.
