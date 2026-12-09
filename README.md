# claude-session-diary

A SessionEnd and PreCompact hook for [Claude Code](https://claude.com/claude-code) that distills each session transcript into a one-paragraph diary entry and appends it to a daily markdown file at `~/diary/YYYY-MM-DD.md`.

The same hook also keeps a local SQLite ledger of what each session did (git actions, edited files, failed tool calls). The `diary` command reads it: `diary radar` lists unfinished work (uncommitted, unpushed, unmerged) with the session that left it, and `diary friction` ranks errors that keep coming back. See [Ledger and radar](#ledger-and-radar-v2) and [Friction ledger](#friction-ledger-v2-slice-2).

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
6. Archives the transcript as a private gzip file and records the session's facts in the SQLite ledger, without a model call (see [Ledger and radar](#ledger-and-radar-v2)).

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
| `SESSION_DIARY_ARCHIVE_DIR` | `~/.local/share/claude-session-diary/archive` | Private gzip transcript archive. |
| `SESSION_DIARY_LEDGER_DB` | `$SESSION_DIARY_STATE_DIR/ledger.db` | Local SQLite evidence ledger. |
| `SESSION_DIARY_LEDGER` | `1` | Set to `0` to turn archive, ledger, backfill and radar off. |
| `SESSION_DIARY_RADAR_LIMIT` | `5` | Max radar lines added at SessionStart. |

The diary directory itself is hardcoded to `~/diary/` — to change it, edit `diary.py`. (Kept hardcoded because most users want one diary across all projects; if there's demand for an env var, open an issue.)

## Ledger and radar (v2)

The capture hook also archives transcripts as private gzip files and records
session facts, git actions and edited paths in a local SQLite ledger. This
runs after the diary write, including sessions with an empty or skipped
digest, and fails open. The new ledger and radar code makes no model calls.
The existing narrative digest still uses Claude.

Run the executable `./diary` wrapper from this checkout:

```bash
./diary radar                    # All known repos, last 30 days, with item ids
./diary radar --all              # Include older items
./diary radar --days 60          # Choose the session age window
./diary radar --repo /path/to/repo
./diary dismiss <id>             # Hide until its git fingerprint changes
./diary backfill                 # Live transcripts and the archive
./diary backfill --projects /path/to/projects --archive /path/to/archive
```

Backfill prefers a live transcript over its archived copy, archives live
files, skips subagent directories, and prints JSON counts of sessions,
events by kind, repos and errors. Counts describe the ledger totals, so
rerunning over the same input gives the same counts. Backfill refreshes
the radar cache for every known repo after ingestion.

The live CLI checks repositories in parallel with eight workers and refreshes
the cache for every repo checked. Items sort by last session timestamp
(newest first), then kind, then branch. By default it shows items whose
last session is within 30 days; `--days N` changes that window and `--all`
includes older items. Both flags work with `--repo PATH`. A footer reports
how many older items were hidden.

Radar checks uncommitted changes in live worktrees containing a recorded
session or event cwd, falling back to the main checkout. Items from other
worktrees include their path. Ref checks use the common git directory, so
removing a linked checkout does not hide the repository. Repositories under
the OS temporary directory are skipped. Detached checkouts show
`(detached)`; colliding repo names show paths (home shortened to `~`).

Only branches with session branch or successful commit, push, branch-create
or checkout evidence are checked for unpushed commits. The count is commits
reachable from the local branch but from no remote ref, including branches
without an upstream. Radar uses singular "1 commit not pushed". Status text
is "uncommitted: 4 changed, 2 untracked", "uncommitted: 4 files", or
"88 untracked files". Recorded branches not merged into the default branch and unpushed feature
branches are suppressed when their upstream is gone, a successful MR merge is
recorded for the branch, or `git cherry` finds no unique patches. The default is `origin/HEAD`, then `main`, then `master`.

Recall appends the first five items in that order for the current repo.
After ledger ingestion, the background capture hook recomputes loose ends
for every repo touched. Only complete scans replace that repo's cache rows, atomically.
Failed git calls, expired deadlines, and unavailable repositories preserve prior
rows and freshness. Each refresh timestamps before scanning; the write transaction
rejects results older than the stored per-repo check timestamp. Complete clean
scans also update that timestamp, even when there are no cache rows.
SessionStart reads cached items with no git subprocesses for them, then
runs at most one live `git --no-optional-locks status --porcelain` for the
current worktree, including when cwd is a subdirectory. Git metadata files
provide the common directory, branch and HEAD without extra git calls.
Matching dismissals are dropped. The header shows cache freshness once,
for example `Loose ends in this repo (ledger, checked 2026-11-27 19:40):`.
A missing per-repo check timestamp is shown as `checked unknown`. Unknown
repositories return before live git status. Recorded cwd paths are resolved before
matching worktrees. Dismissal looks up live radar items, then cached items, then a
live check of the current worktree, including worktrees absent from the ledger. Its 300 ms guard
covers local identity lookup, read-only SQLite access and the status call;
a timed-out status retains cached items. Each background/live git call
also has a two-second timeout. Whole recall process target: under about
150 ms in typical repos; the cache avoids scanning other worktrees at startup.

Shell extraction expands home and environment variables for both `cd` and
`git -C`, and recognizes `env VAR=x git ...`. Stored command details redact
embedded Authorization and PRIVATE-TOKEN headers, token options, and URL query
tokens.

Everything stays local. The archive contains full transcripts. The ledger
stores matched subcommands, rejoined with `shlex.join` and truncated to 300
characters, plus edited paths, parsed SHAs, branch refs and MR/PR URLs.
Command details redact URL credentials and token/header values after
`--token`, `-t`, `PRIVATE-TOKEN:`, and `Authorization:`. This is targeted
redaction, not a general secret detector. Apart from the redacted error lines described below, tool result text is not stored.
Files are private (0600); newly created archive directories are 0700.
Existing archive directories retain their permissions. See the configuration
table for storage overrides. `SESSION_DIARY_LEDGER=0` turns this layer off
without disabling the existing diary digest.

Repo identity is the resolved git common directory, independent of origin;
origin URL is stored separately. Existing slice-1 origin-based keys migrate
on ledger writes. Session IDs come from transcript filenames, even when
records contain resumed/forked IDs. Git identity subprocesses finish before
ingest opens its write transaction.

Shell extraction removes heredoc bodies and unquoted redirections (operators
and targets, including `2>&1`) before quote-aware tokenization,
splits shell operators, and keeps only the left command of a pipeline.
It handles leading environment assignments, git global options, shell
`cd` home/variable expansion, gh/glab repo flags, and glab API MR creation
and merge calls. `cd` without an argument or with `-` retains the previous
known cwd. Tool calls and results must both be present in the extracted
range; missing results produce no Bash events. Arbitrary shell execution,
functions and command substitutions are not interpreted.
Quiet commits (`git commit -q`) print no `[branch sha]`, so their parsed
commit ref stays empty.

Dismissals use branch HEAD, plus the porcelain status hash for uncommitted
items, so editing an already modified file without changing its status may
leave that item dismissed.

## Sessions from another machine

`diary pull` uses local rsync and SSH to mirror transcripts from another
machine's `.claude/projects/`, then sends idle, new or grown sessions through
the diary digest, archive and ledger pipeline. The remote machine needs
`rsync` installed (native Windows OpenSSH alone is insufficient). Configure
an SSH host alias with non-interactive access.
Only direct project transcripts are mirrored, excluding subagent trees.
Remote hosts are trusted like the local machine: your own machines with SSH
access. Pull must still prevent remote files from changing local permissions,
writing outside the mirror or forging diary sections, and must bound digest
retries and preserve session offsets. Mirrors and state directories are private
(`0700`); pull creates private files (`0600`) under umask `077`. Rsync copies
only regular files and directories, enforcing these modes.

Set `SESSION_DIARY_REMOTES` to space-separated SSH aliases, or pass repeatable
`--host` options. `SESSION_DIARY_REMOTE_DIR` defaults to
`~/.local/share/claude-session-diary/remote`; each host has its own subdirectory.
`SESSION_DIARY_STATE_DIR` overrides the shared capture and pull state directory,
which defaults to `~/.local/state/claude-session-diary`. Pull checkpoints and
the lock live in `<state dir>/remote-pull/` (`state.json` and `lock`), protected
from capture checkpoint pruning. Seeded capture checkpoints remain directly
in `<state dir>/<session-id>.json`. `SESSION_DIARY_LOG`, if
set, receives capture stdout and stderr; an append-open failure aborts before
any capture or checkpoint changes. Pull logs JSON lines to stderr.
Remote entries use the transcript's last timestamp in local time and add
`@<host>` to the project heading via `SESSION_DIARY_ENTRY_TS` and
`SESSION_DIARY_HOST`.

Both `diary` and `claude` must be on cron's PATH. Adjust the PATH for your
installation, seed once, then schedule pulls:

```cron
PATH=/home/you/.local/bin:/usr/local/bin:/usr/bin:/bin
0 * * * * diary pull --host example-host
```

The default idle threshold is 30 minutes (`--idle-minutes` overrides it).
A host with no pull-state keys must first be seeded with `--seed`; otherwise
pull skips it before transfer and prints instructions. Use `--all` to bypass
this guard and digest all eligible historical sessions instead. `--dry-run` syncs into a
temporary mirror and prints `Would capture <key>` or `Would skip headless <key>`
for eligible sessions without changing persistent mirrors or state.
`--seed --dry-run` prints how many transcripts would be seeded,
including active ones. Overlapping pulls exit without doing work.

Exit codes are 0 for success, 1 for transfer or capture failures, and 2 when
any host is unseeded (2 takes precedence over 1). Rsync exits 23 and 24 are
logged as partial transfers and the available transcripts are still selected,
except during `--seed`, where they fail the seed so no old transcript is missed.
Capture exit 3 (the digest call failed, for example a usage limit) is retried on
every later pull for up to 48 hours at the same transcript size. The first
failed attempt after that window (never a skipped run, such as time offline)
makes pull checkpoint that size and reports `remote_capture_gave_up` with reason
`exit3_48h`. A size change, success or another failure resets the window.
Other failures retry too, but after three at the same transcript size pull
logs and prints that it gave up and checkpoints that size.
Growth starts a fresh attempt count.

Headless `claude -p` sessions (every user/assistant message has entrypoint `sdk-cli`,
for example scheduled scripts) are checkpointed without a digest: they are not
interactive work, and a digest of one tends to follow its prompt instead.
A message missing its entrypoint, as in older Claude Code, makes a session
non-headless. Other record types do not affect this check.

To import old sessions into the ledger without generating historical digests,
seed first, then backfill once using the same state directory:

```bash
export SESSION_DIARY_STATE_DIR="$HOME/.local/state/claude-session-diary"
diary pull --host example-host --seed
diary backfill --projects "$HOME/.local/share/claude-session-diary/remote/example-host" --host example-host
```

Use your configured mirror root in the backfill path if you changed it.
Seeding checkpoints all mirrored sessions, including active ones, without
overwriting existing per-session capture state. Later pulls capture growth.
Backfill populates the ledger and archive only, with no diary digests.
`--host` keeps backfilled sessions apart from local checkouts, as pull does:
their events are recorded without a local repository, even when the other
machine uses the same path. Radar therefore does not check git state for
sessions from the other machine.

## Friction ledger (v2 slice 2)

The deterministic extractor records recurring failures from every tool. The
ledger stores redacted error lines and failing/recovery commands, each limited
to 200 characters, plus normalized signatures, categories, timestamps and
session IDs. It makes no model calls. Redaction reuses the existing token,
header and URL-credential rules; it is not a general secret detector.

Categories are `guard` (hook, worktree isolation and safety denials), `harness`
(tool protocol errors), `user_reject`, `cli` (Bash exit with a meaningful error
line), and `other`. Generic non-zero exits without an error line are skipped.
Signatures normalize ANSI escapes, paths, SHAs, numbers and whitespace.

```bash
./diary friction                         # Last 30 days, ranked by session count
./diary friction --days 60 --category guard
./diary friction --repo /path/to/repo
./diary friction --all                    # Include older occurrences
./diary friction --noted                  # Only signatures with user notes
./diary friction show <sig>               # Full text and occurrences
./diary friction note <sig> "Read the file before editing."
./diary friction note <sig> --clear
./diary friction export                   # JSON lines for scripting
./diary friction mute <sig>               # Stop hints for this signature
./diary friction unmute <sig>
./diary backfill                          # Populate from existing transcripts
```

The table sorts by distinct session count, then newest occurrence. Noted
signatures have a `*` marker. Each signature shows `note:` when present,
otherwise `next similar success:` if recorded. Report text truncates at word
boundaries; `show` prints the full normalized signature text. Existing signature
IDs are preserved (the hash still uses the first 140 normalized characters).
Re-ingestion updates stored text, preserving notes and mute settings. The
additive migration does not reclassify old recoveries; fresh extraction uses
the new rules. Legacy JSON inputs are hidden in reports.

A Bash recovery is the next successful Bash result within the next five tool
calls with the same first binary after shell wrapper handling and token Jaccard
similarity >= 0.4. Tokens use `[\w./-]{3,}`; the threshold is the module constant
`extract.RECOVERY_JACCARD_THRESHOLD`. A file-tool recovery is the next successful
result of any tool targeting the identical nonempty `file_path` within five
calls. Other failures have no recovery. Non-Bash commands store and display only
`<Tool> <file_path>`, never JSON input. Calls and results must be inside the
extracted byte range, and the success must return after the failure. Candidates
are ordered by result arrival. These are similar successes, not verified fixes.

Notes are user-written, nonblank text of at most 300 characters. The additive
`signature.note TEXT` migration preserves existing rows. `--noted` filters the
report; `export` emits JSON lines with exactly `sig_id`, `category`, `sessions`,
`count`, `text`, and `note` (null if absent), using the same filters and ordering.
Use `--all export` to include old occurrences when drafting notes.

Optionally add the `PostToolUseFailure` block from `settings.json.example`,
with matcher `*` and the absolute path to executable `hint.sh`. It reads the
ledger without writing to it and adds `additionalContext` only for signatures
with a note, seen in at least two other sessions, not categorized as
`user_reject`, and not muted. Automatic recoveries never appear in hints.
Each signature is hinted once per session. The exact text is
`Diary (seen in N earlier sessions): <note>`. The 300-character limit applies
to the note, with the prefix added in full. The hook has a 150 ms budget and
fails open on missing, locked or unavailable ledgers, including ledgers that
have not yet received the note migration through a normal ledger open.
The Python entrypoint counts imports and reserves 20 ms for startup. Slow
interpreter startup or shell logging can still exceed the wall-clock target.

Private 0600 deduplication state lives in
`$SESSION_DIARY_STATE_DIR/hints/<session_id>.json`; files older than seven days
are pruned when a hint is eligible. Concurrent hooks use a nonblocking file
lock. `SESSION_DIARY_HINTS=0` disables hints only; `SESSION_DIARY_LEDGER=0`
disables the ledger layer and hints. Removing the optional hook also disables
hint injection. Muting preserves the signature in reports.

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

The tests need only Python and git. They cover the diary's file shape, fail-open semantics and the `capture.main()` wire-up, transcript extraction and secret redaction, the ledger schema and migrations, radar checks against real temporary git repositories, friction signatures and recoveries, and the hint hook. They never call the Claude CLI or touch your real diary, state or archive directories. CI runs the suite on Python 3.10 and 3.12 for every push and pull request.

To contribute, open an issue or a pull request against `main`. Keep the code stdlib only, keep every hook fail-open, and add a test with each change.

## Layout

```
capture.sh        # SessionEnd/PreCompact hook entrypoint (fire-and-forget wrapper)
capture.py        # Digest pipeline: transcript to Haiku narrative plus metadata footer, then ledger
diary.py          # Append-only writer for ~/diary/YYYY-MM-DD.md
metadata.py       # Transcript JSONL to token, duration and tool stats
recall.sh         # OPTIONAL SessionStart hook entrypoint
recall.py         # Project-scoped diary entries and radar items as additionalContext
archive.py        # Private gzip archive of transcripts
extract.py        # Deterministic transcript extraction: git actions, edits, tool errors, redaction
ledger.py         # SQLite ledger: schema, ingestion, friction queries, notes
radar.py          # Loose-end checks (uncommitted, unpushed, not merged) and radar cache
cli.py            # The diary command: radar, dismiss, backfill, friction
diary             # Executable wrapper for cli.py
hint.sh           # OPTIONAL PostToolUseFailure hook entrypoint
hint.py           # Looks up a failing call's signature and returns the user's note
docs/v2/          # Design notes for the ledger, radar and friction slices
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
