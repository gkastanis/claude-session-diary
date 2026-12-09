# Reference

Technical reference for `claude-session-diary`.

- [How capture and summaries work](#how-capture-and-summaries-work)
- [Set up recall at session start](#set-up-recall-at-session-start)
- [Track unfinished work with the ledger and radar](#track-unfinished-work-with-the-ledger-and-radar)
- [Understand the friction report and hints](#understand-the-friction-report-and-hints)
- [Pull sessions from another machine](#pull-sessions-from-another-machine)
- [Use with Obsidian](#use-with-obsidian)
- [Commands and options](#commands-and-options)
- [Environment variables](#environment-variables)
- [File locations](#file-locations)
- [Design notes, testing, and layout](#design-notes-testing-and-layout)

## How capture and summaries work

Claude Code sessions are ephemeral, and raw transcript files are large. Writing a short prose summary per session into a daily file gives you a readable trail that pairs with `git log` for code changes and with whatever AI memory system you use for facts.

### Storage and scope

| | Storage | Recall |
|---|---|---|
| **Where** | `~/diary/YYYY-MM-DD.md` (one file per day, all projects mixed) | `recall.sh` injects only the current project's recent entries |
| **Why** | One chronological journal you can flip through like a notebook or Obsidian vault | At session start you want this repository's context, not yesterday's unrelated work |

Each section heading has the format `## HH:MM — <project-slug>`, so the same file is readable top to bottom and filterable per project for recall.

### Capture pipeline

On `SessionEnd` (and on `PreCompact` if configured), `capture.sh` spawns `capture.py` in a detached background subprocess and returns immediately so Claude Code can exit. Structured JSONL logs go to `~/.claude/logs/claude-session-diary.jsonl` (override with `$SESSION_DIARY_LOG`).

`capture.py` then runs these steps:

1. Reads `transcript_path`, `cwd`, `session_id`, and `hook_event_name` from the hook event JSON on stdin.
2. Snapshots the byte offset at the end of the last complete newline so a line still being written is not split or double-counted.
3. Condenses the transcript stretch (since the previous digest's offset) to the user's messages (including mid-turn `queued_command` attachments), Claude's text replies, one line per tool call (up to 160 characters), and failed tool results (up to 300 characters). Successful tool output, thinking blocks, metadata or compact-summary records, and harness reminders (`<system-reminder>`, `<local-command-*>`, `<command-*>`, `<task-notification>`) are left out. The raw read caps at the last 50 MB and the condensed text caps at the last 120,000 characters.
4. Runs a bare headless `claude -p` digest call using `SESSION_DIARY_MODEL` (default `claude-haiku-5-5`) with `--setting-sources ""`, `--strict-mcp-config`, `--tools ""`, `--disable-slash-commands`, and `--no-session-persistence`. The transcript goes on stdin, never in argv, with a 120-second timeout.
5. Appends the narrative to today's diary file under `## HH:MM — <project-slug>`. Entries written at `PreCompact` use `<project-slug> (before compact)`. Entries pulled from another machine append `@<host>` (for example `## HH:MM — <project-slug> @example-host`).
6. Archives the transcript as a private gzip file and records the session's facts in the local SQLite ledger, with no model call. This step runs after the diary write, including for sessions with an empty or skipped digest, and fails open.

One session can be digested several times: once per compaction, then at session end. Each digest reads only the bytes written since the previous digest and receives up to 5 earlier entries of the same session as context, so entries build on each other instead of repeating. The byte offset and last 5 entries are stored per session in `~/.local/state/claude-session-diary/<session-id>.json`. State files untouched for 30 days are pruned.

The project slug comes from `git rev-parse --show-toplevel` of the session's working directory (slugified to lowercase ASCII letters, digits, and hyphens), falling back to the working directory name. For sessions pulled from another machine (`SESSION_DIARY_HOST` set), git is skipped and the working directory name is used directly.

The diary directory is hardcoded to `~/diary/` (kept fixed because most users want one diary across all projects; open an issue if you want an environment variable). To change it, edit both `diary.py` and `recall.py`.

### Digest prompting and failure handling

`capture.py` sends a single `DIGEST_PROMPT` asking for 1 to 3 sentences of past-tense plain prose, with good and bad examples. The response goes directly into the diary with no JSON schema or structured parsing, so the worst case is an awkward sentence rather than a broken hook. Leading `#` markers are stripped so model output cannot forge a new `## ` section heading, and narratives are capped at 1,500 characters.

- If the model judges the session had nothing memorable, it returns a single `-`. The entry then holds only the metadata footer (or nothing if the footer is disabled).
- If the digest call fails at `PreCompact`, nothing is written and the session offset is not advanced, so the next digest of the session covers that stretch.
- If the digest call fails at `SessionEnd` (without `SESSION_DIARY_STRICT_EXIT=1`), there is no later digest, so the metadata footer is written alone (if enabled and present).

### Metadata footer

By default, each entry ends with one italics line summarizing the stretch:

```
_22m · 47.3K in / 8.2K out · 312K cache · 12 tools · claude-opus-4-7 · session 8e1b4d27-0a6c-4f39-b5e2-7c9d1a3f6b48_
```

Fields are computed locally from the transcript JSONL with no API calls:

- **Duration:** First to last assistant timestamp in the stretch.
- **Input / output tokens:** Summed across all assistant responses, counted once per response (Claude Code stores one response as several transcript records that repeat the same usage).
- **Cache:** Sum of `cache_read_input_tokens`.
- **Tools:** Count of `tool_use` content blocks across assistant messages.
- **Model:** Most-used model in the stretch.
- **Session:** Session ID, which names the transcript. Find it with `ls ~/.claude/projects/*/<session-id>.jsonl`, or resume the session with `claude --resume <session-id>`.

When a session is digested across compactions, each entry's footer covers only its own byte range, so the footers of one session add up.

Dollar cost is deliberately not computed because pricing changes by model and tier while raw token counts stay valid. Parse the footer lines downstream with a current price table if you need cost reporting.

Set `SESSION_DIARY_METADATA=0` in the hook environment to turn off the stats footer. When a narrative is written, `_session <session-id>_` is still written on its own line.

## Set up recall at session start

The base install is write-only and works without recall. To inject recent diary entries and unfinished work for the current repository into Claude's context (`additionalContext`) when a new session starts, add the `SessionStart` hook to `~/.claude/settings.json`:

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

Tune recall with:

| Variable | Default | Purpose |
|---|---|---|
| `SESSION_DIARY_LOOKBACK_DAYS` | `30` | How many days back to scan diary files. |
| `SESSION_DIARY_RECALL_LIMIT` | `5` | Max diary entries surfaced per session. |
| `SESSION_DIARY_RADAR_LIMIT` | `5` | Max radar items appended at session start. |

When matching diary sections to the current repository, `recall.py` strips `(before compact)` and `@<host>` suffixes from headings and orders entries newest first.

If the ledger exists and `SESSION_DIARY_LEDGER` is not `0`, recall appends up to `SESSION_DIARY_RADAR_LIMIT` (default 5) radar items for the current repository under a single freshness header, for example:

```
Loose ends in this repo (ledger, checked 2026-11-27 19:40):
```

A missing per-repo check timestamp is shown as `checked unknown`.

To keep session startup fast (target under about 150 ms in typical repositories), `recall.py`:

- Reads cached radar items from SQLite in read-only mode with no git subprocesses for other worktrees.
- Resolves the common git directory, current branch, and `HEAD` directly from git metadata files (`radar.local_checkout`).
- Returns before running live git status if the repository is unknown to the ledger or under the OS temporary directory.
- Runs at most one live `git --no-optional-locks status --porcelain --untracked-files=all` for the current worktree (including when `cwd` is a subdirectory) and drops matching dismissals.
- Applies a 300 ms guard covering local identity lookup, read-only SQLite access, and the live status call. If the status call times out, cached items are retained.

## Track unfinished work with the ledger and radar

The **ledger** is a local SQLite database (`$SESSION_DIARY_STATE_DIR/ledger.db`) that stores structured facts extracted from session transcripts: sessions, repositories, git actions, edited files, recurring tool errors, cached radar items, and dismissals. Ledger extraction, archiving, backfill, and radar make no model calls. Set `SESSION_DIARY_LEDGER=0` to disable this entire layer without disabling the diary digest.

### Running radar, dismiss, and backfill

Run the executable `./diary` wrapper from the repository checkout:

```bash
./diary radar                    # All known repos, last 30 days, with item ids
./diary radar --all              # Include older items
./diary radar --days 60          # Choose the session age window
./diary radar --json             # JSON array for scripts
./diary radar --repo /path/to/repo
./diary dismiss <id>             # Hide until its git fingerprint changes
./diary backfill                 # Live transcripts and the archive
./diary backfill --projects /path/to/projects --archive /path/to/archive
```

- **`diary radar`:** Checks known repositories in parallel with 8 workers and refreshes the cache for every repository checked. Items sort by last session timestamp (newest first), then kind, then branch. By default, items whose last session is within 30 days are shown; `--days N` changes that window and `--all` includes older items. Both flags work with `--repo PATH`. When older items are hidden, a footer reports how many (`<N> more older than <days> days (diary radar --all)`).
- **`diary dismiss <id>`:** Hides an item until its git fingerprint changes. Lookup checks live radar items, then cached items, then a live check of the current worktree (including worktrees absent from the ledger, with a 2-second deadline). Dismissals fingerprint branch `HEAD`, plus the SHA-1 hash of porcelain status for uncommitted items, so editing an already-modified file without changing its porcelain status can leave that item dismissed.
- **`diary backfill`:** Prefers a live transcript over its archived copy, archives live files, skips subagent directories, and prints JSON counts of `sessions`, `events` (by kind), `repos`, and `errors`. Counts reflect total rows in the ledger, so rerunning over the same input produces the same counts. Backfill refreshes the radar cache for every known repository after ingestion.

`diary radar --json` uses the table's filters and ordering. It prints one UTF-8 JSON array on stdout, or `[]` when no items match. The hidden-older count goes to stderr. These fields will not be renamed or removed; future versions may add fields:

| Field | Value |
|---|---|
| `id` | Item ID used by `diary dismiss`. |
| `repo_name` | Repository name. |
| `repo_path` | Main checkout path. |
| `branch` | Branch name. |
| `kind` | `uncommitted`, `unpushed`, or `not_merged`. |
| `text` | Description of the unfinished work. |
| `last_ts` | ISO timestamp as stored in the ledger. |
| `age_days` | Integer elapsed days since `last_ts`, or `null` if unknown. |
| `session_id` | Session that left the work. |

Both `diary radar --repo` and `diary friction --repo` accept a path or a ledger repo name. Existing paths take precedence. A value without `/` that does not exist is looked up by name. Ambiguous names report all matching paths; unknown names report an error. Both errors exit with code `2`.

### What radar checks

- **Uncommitted changes:** Checked in live worktrees containing a recorded session or event `cwd` (resolved before matching), falling back to the main checkout. Items from linked worktrees include their path (home shortened to `~`). Status text formats as `uncommitted: 4 changed, 2 untracked`, `uncommitted: 4 files`, or `88 untracked files`.
- **Unpushed commits:** Checked only on branches with recorded session branch or successful `commit`, `push`, `branch_create`, or `checkout` evidence. The count is commits reachable from the local branch and from no remote ref (`git rev-list --count refs/heads/<name> --not --remotes`), including branches without an upstream. Singular count prints `1 commit not pushed`.
- **Unmerged branches:** Checked on branches with successful `branch_create` evidence that are not merged into the default branch.
- **Default branch and suppression:** The default branch is `origin/HEAD`, then `main`, then `master` (with release-line upstream bases such as `origin/1.1.x` also considered when appropriate). Recorded unmerged branches and unpushed feature branches are suppressed when their upstream is `[gone]`, a successful MR merge (`mr_merge`) is recorded for the branch, `git cherry` finds no unique patches, or a `<nid>-...` issue branch (with a 6+ digit numeric prefix and no sibling branch for the same issue) is covered by a later `#<nid>` squash commit on a base touching all changed files.
- **Worktrees and naming:** Ref checks use the common git directory, so removing a linked checkout does not hide the repository. Repositories under the OS temporary directory are skipped. Detached checkouts show `(detached)`. Colliding repository names show their paths (home shortened to `~`).

### Cache refresh rules

After ledger ingestion, the background capture hook recomputes unfinished work for every repository touched. Only complete scans replace a repository's cache rows, atomically. Failed git calls, expired deadlines, and unavailable repositories preserve prior cache rows and freshness. Each refresh records its timestamp before scanning, and the write transaction rejects results older than the stored per-repo check timestamp (`radar_checked_at`). Complete clean scans update `radar_checked_at` even when there are no cache rows. Each background or live git call has a 2-second timeout.

### Repository identity and shell extraction

Repository identity is the resolved git common directory, independent of `origin`; `origin_url` is stored separately. Older origin-based keys migrate automatically on ledger writes. Session IDs come from transcript filenames, even when transcript records contain resumed or forked session IDs. Git identity subprocesses finish before `ingest` opens its SQLite write transaction.

Shell extraction (`extract.py`) parses Bash tool calls deterministically:

- Removes heredoc bodies and unquoted redirections (operators and targets, including `2>&1`) before quote-aware tokenization, splits shell operators, and keeps only the left command of a pipeline.
- Recognizes leading environment variable assignments and `env VAR=x git ...`.
- Expands `~` and environment variables for both `cd` and `git -C`. `cd` without an argument or with `-` retains the previous known `cwd`.
- Handles git global options (`-C`, `-c`, `--git-dir`, `--work-tree`, `--namespace`), `gh` and `glab` repository flags (`-R`, `--repo`, `--hostname`), `gh pr` and `glab mr` create/merge commands, and `glab api` calls creating (`POST`) or merging (`PUT .../merge`) merge requests.
- Tool calls and their results must both appear in the extracted byte range; missing results produce no Bash events.
- Arbitrary shell execution, shell functions, and command substitutions are not interpreted.
- Quiet commits (`git commit -q`) print no `[branch sha]`, so their parsed commit ref stays empty.

### Privacy, permissions, and redaction

Everything in the archive and ledger stays local. The archive stores full compressed transcripts (`0600` files; newly created archive directories are `0700`; existing archive directories retain their permissions). The ledger database is created `0600`.

The ledger stores matched subcommands rejoined with `shlex.join` and truncated to 300 characters, plus edited paths (`Edit`, `Write`, `MultiEdit`, `NotebookEdit`), parsed SHAs, branch refs, and MR/PR URLs. Apart from redacted error lines (see below), tool result text is not stored.

Command and error redaction masks:

- URL credentials (`://user:pass@`)
- Known token prefixes (`sk-ant-`, `sk-`, `ghp_`, `gho_`, `ghs_`, `github_pat_`, `glpat-`, `xox[abpr]-`, `AKIA...`, JWT `eyJ...`)
- Secret-named assignments (names matching `key`, `token`, `secret`, `pass`, `auth`, `cred`, `session`, excluding after `git -c`)
- Option values after `--password`, `--passwd`, `--api-key`, `--apikey`, `--secret`, `--token`, `--auth`, and `-t`, plus `-p` passwords for `mysql`, `docker`, `psql`, and `sshpass`
- Header values after `*-Key:`, `*-Token:` (including `PRIVATE-TOKEN:`), `Authorization:` (including `Bearer` and `Basic`), and `Cookie:`
- Inline/query `token=` values

This is targeted redaction, not a general secret detector.

## Understand the friction report and hints

The deterministic extractor records recurring tool failures from every tool with no model calls. The ledger stores redacted error lines (`detail`) and failing/recovery commands (each capped at 200 characters), plus normalized signatures (up to 1,000 characters), categories, timestamps, and session IDs. Redaction reuses the targeted rules above.

### Categories and signatures

Error categories are:

- `guard`: `PreToolUse` hook errors or blocks and worktree isolation messages.
- `classifier`: auto mode classifier refusals and built-in Claude Code safety checks.
- `harness`: tool protocol errors starting with `<tool_use_error>`.
- `user_reject`: tool calls rejected by the user.
- `cli`: Bash `Exit code N` failures that include a meaningful error line (generic non-zero exits without an error line are skipped).
- `other`: all other tool failures.

Signatures strip ANSI escapes, redact secrets, replace paths with `<path>`, 7 to 40 character hex SHAs with `<sha>`, and numbers with `<n>`, and collapse whitespace (capped at 1,000 characters). The 8-character signature ID (`sig_id`) is the first 8 hex characters of the SHA-1 hash of the normalized signature text (up to 1,000 characters).

Classifier refusals are safety judgments about a requested action. Ask the user before proceeding or have them run the command. Hook guards are rules the user set.

Classifier signatures have the form `classifier: <action label> [<reason>]`. The reason comes from `Reason: [<reason>]`, so brackets in an embedded command are ignored. Refusals without that field use `built-in safety check`, `server-side`, or `no verdict` as their reason.

For compound Bash commands, the label uses the highest-ranked action: git push, git history rewrite, git commit, crontab, remote shell, rm, then chmod/chown. Remaining commands have equal rank, so the first wins. The parser examines shell wrappers, shell command strings, loops, groups, function bodies, case branches, and command substitutions. Labels normalize paths, SHAs, and numbers and are limited to 60 characters. Other tools use the tool name. If action parsing fails, the label is `Bash`.

Refusals must start with a recognized denial message. A failing command that prints classifier text keeps its ordinary Bash error signature.

### Commands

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

Report behavior:

- Sorted by distinct session count (highest first), then newest occurrence, then `sig_id`.
- Noted signatures display a `*` marker.
- Each signature prints `note:` when a note exists, otherwise `next similar success:` if a recovery was recorded.
- Table lines wrap/truncate at word boundaries (up to terminal width, max 110 columns); `show` prints the full normalized signature text, occurrences, failing commands, and (when unnoted) recorded recoveries.
- Re-ingestion updates stored signature text and category when a newer or equal timestamp is seen, while preserving notes and mute settings.
- Legacy JSON inputs stored for non-Bash tools are hidden in reports and displayed as `<Tool> <file_path>`.
- Existing hook and worktree guard signature IDs are preserved.

### Upgrade an existing ledger

1. Run `./diary friction` to open the ledger and see the rebuild notice.
2. Run `./diary backfill` to re-extract live and archived transcripts.
3. If you imported sessions from mirrors, run `./diary backfill --projects <mirror>/<host> --host <host>` for each host.

Run every backfill with the same `SESSION_DIARY_REMOTE_DIR` that `diary pull` uses. A plain backfill recognises an archived session as remote only by its earlier transcript path under that directory.
4. Check that each JSON result has `"errors": 0`. Fix unavailable or corrupt inputs and rerun any backfill that reports errors.
5. Run `./diary friction --all` to inspect the rebuilt report.

The upgrade from friction schema 2 to 3 rebuilds only classifier entries. Other errors, recoveries, signatures, notes, and mutes stay intact. Hook and worktree guard notes and mutes survive. Earlier schema upgrades rebuild all friction data and reattach saved annotations when their redacted 140-character prefix matches exactly one rebuilt signature. The rebuild reminder stays until backfill completes with zero errors.

Old classifier annotations cannot carry over to the new action-specific signatures. They stay in `friction_annotation`. After backfill, friction prints that rebuild's unattached count once on stderr. Leftovers from earlier upgrades are not counted again. Review the new classifier signatures and add any desired notes or mutes with `friction note` or `friction mute`.

### Recovery matching

- **Bash failures:** The next successful Bash result within the next 5 tool calls that runs the same first binary (after shell wrapper handling) and has token Jaccard similarity >= `0.4` (tokens match `[\w./-]{3,}`; module constant `extract.RECOVERY_JACCARD_THRESHOLD`).
- **File-tool failures:** The next successful result of any tool targeting the identical nonempty `file_path` within 5 tool calls.
- **Other failures:** No recovery is recorded.

Non-Bash commands store and display only `<Tool> <file_path>`, never JSON input. Both the tool call and its result must fall inside the extracted byte range, and the success must return after the failure. Candidates are checked in result-arrival order. Recorded recoveries are similar successes, not verified fixes.

### Notes and JSON export

Notes are user-written, nonblank text of 1 to 300 characters. `--noted` filters the report to signatures with notes.

`export` prints JSON lines with exact keys `sig_id`, `category`, `sessions`, `count`, `text`, and `note` (`null` if absent), honoring the same filters and sort order as the table. Place filter flags before `export`, for example `./diary friction --all export` when drafting notes from older history.

### Optional failure-hint hook

To surface your notes to Claude automatically when a recurring error returns, add the `PostToolUseFailure` block from `settings.json.example` (with matcher `*` and the absolute path to executable `hint.sh`):

```json
{
  "hooks": {
    "PostToolUseFailure": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/projects/claude-session-diary/hint.sh"
          }
        ]
      }
    ]
  }
}
```

How `hint.py` works:

Claude Code does not run `PostToolUseFailure` for permission denials or validation-rejected calls. Notes on classifier, worktree-guard, and harness signatures appear in `diary friction` reports but never as hints. The ledger also excludes the `classifier` category from hint lookups.

- Opens the ledger read-only and never writes to it.
- Returns `additionalContext` only for signatures that have a user note, appeared in at least 2 other sessions, are not categorized as `user_reject` or `classifier`, and are not muted. Automatic recoveries never appear in hints.
- Emits the exact text `Diary (seen in N earlier sessions): <note>`. The 300-character limit applies to the note; the prefix is added in full.
- Hints each signature at most once per session. Private `0600` deduplication state lives in `$SESSION_DIARY_STATE_DIR/hints/<session_id>.json` with a nonblocking file lock (`<session_id>.lock`). State files older than 7 days, and their lock files, are pruned when a hint is eligible.
- Runs under a 150 ms budget (the Python entrypoint counts module imports and reserves 20 ms for startup, leaving 130 ms inside Python) and fails open on missing, locked, or unavailable ledgers (including ledgers that have not yet received the `note` column migration through a normal ledger open). Slow interpreter startup or shell logging can still exceed the wall-clock target.
- Disable hints only with `SESSION_DIARY_HINTS=0`, disable the ledger layer and hints together with `SESSION_DIARY_LEDGER=0`, or remove the hook. Muting a signature (`./diary friction mute <sig>`) suppresses hints while keeping the signature in reports.

### Worktree guard notes

Claude Code does not fire `PostToolUseFailure` for refusals before execution, so worktree isolation refusals cannot show failure hints. In a worktree session, `SessionStart` instead shows non-empty, unmuted notes on `guard` signatures whose text starts with `This session is isolated in the worktree`. It ranks them by distinct session count, removes duplicate notes, and keeps complete lines within 1500 characters.

For sessions that enter a worktree later, add the optional `PostToolUse` block from `settings.json.example`, with matcher `EnterWorktree` and the absolute path to executable `worktree_notes.sh`. Both hooks share the same claim state as failure hints and show this set of notes once per session, and again at the `SessionStart` that follows a compaction (source `compact`), because compaction can drop them from context. `SESSION_DIARY_HINTS=0` or `SESSION_DIARY_LEDGER=0` disables both paths. The entry hook has the same 150 ms budget and fail-open behavior as the failure hook; startup shares recall's 300 ms ledger budget.

Each delivery appends a `worktree_notes_shown` JSON line to `SESSION_DIARY_LOG` (default `~/.claude/logs/claude-session-diary.jsonl`) with `session_id`, `count` of notes, and `hook` (`SessionStart` or `PostToolUse`). Logging failures do not block delivery.

## Pull sessions from another machine

`diary pull` uses local `rsync` and SSH (`ssh -o BatchMode=yes -o ConnectTimeout=10`) to mirror direct project transcripts (`/*/*.jsonl`, excluding subagent trees) from another machine's `.claude/projects/`, then sends idle, new, or grown sessions through the diary digest, archive, and ledger pipeline.

### Requirements and configuration

- Install `rsync` on the remote machine (native Windows OpenSSH alone is insufficient).
- Configure an SSH host alias with non-interactive access. Host aliases must match `[A-Za-z0-9][A-Za-z0-9_.-]*`.
- Pass repeatable `--host` flags or set `SESSION_DIARY_REMOTES` to space-separated SSH host aliases.
- Mirrors are stored under `SESSION_DIARY_REMOTE_DIR` (default `~/.local/share/claude-session-diary/remote`), one subdirectory per host.
- Pull state (`state.json`) and lock (`lock`) live in `<state dir>/remote-pull/`, separate from per-session capture checkpoints so checkpoint pruning does not remove them (legacy `<state dir>/remote-pull.json` is migrated automatically). Seeded capture checkpoints remain directly in `<state dir>/<session-id>.json`.
- If `SESSION_DIARY_LOG` is set, it receives capture stdout and stderr; an append-open failure aborts (exit 1) before any capture or checkpoint change. Pull logs JSON lines to stderr.
- Remote diary entries use the transcript's last timestamp in local time (via `SESSION_DIARY_ENTRY_TS`) and append `@<host>` to the project heading (via `SESSION_DIARY_HOST`).

### Seeding, scheduling, and historical backfill

A host with no pull-state keys must be seeded first with `--seed`; otherwise pull skips it before transfer and prints instructions (exit 2). Pass `--all` to bypass this guard and digest all eligible historical sessions instead.

To seed a host and optionally import its old sessions into the local ledger and archive without generating historical diary digests:

```bash
export SESSION_DIARY_STATE_DIR="$HOME/.local/state/claude-session-diary"
diary pull --host example-host --seed
diary backfill --projects "$HOME/.local/share/claude-session-diary/remote/example-host" --host example-host
```

Use your configured mirror root in the backfill path if you changed `SESSION_DIARY_REMOTE_DIR`. Seeding checkpoints all mirrored sessions, including active ones, without overwriting existing per-session capture state; later pulls capture growth. `--host` keeps backfilled remote sessions apart from local checkouts, matching `diary pull`: their events are recorded without a local repository even when both machines share the same path, so radar does not check local git state for remote sessions.

Both `diary` and `claude` must be on cron's `PATH`. After seeding, schedule pulls:

```cron
PATH=/home/you/.local/bin:/usr/local/bin:/usr/bin:/bin
0 * * * * diary pull --host example-host
```

### Options, headless filtering, retries, and exit codes

- `--idle-minutes N`: Only capture transcripts unmodified for at least `N` minutes (default `30`).
- `--dry-run`: Syncs into a temporary mirror and prints `Would capture <key>` or `Would skip headless <key>` (with byte size and path) without changing persistent mirrors or state. `--seed --dry-run` prints how many transcripts would be seeded, including active ones.
- Overlapping pulls detect the nonblocking lock and exit `0` without doing work.
- **Headless sessions:** `claude -p` runs where every `user` and `assistant` message has `entrypoint` `"sdk-cli"` (for example scheduled scripts) are checkpointed without a digest, because they are not interactive work and a digest tends to follow their prompt. A message missing `entrypoint` (older Claude Code) marks the session as non-headless; other record types do not affect this check.
- **Exit codes:** `0` for success (or no hosts configured, or overlapping lock), `1` for transfer, state, log-open, or capture failures, and `2` when any host is unseeded (`2` takes precedence over `1`).
- **Partial rsync transfers:** `rsync` exits `23` and `24` are logged as partial transfers and available transcripts are still processed, except during `--seed`, where they fail the seed so no old transcript is missed.
- **Capture exit 3 retries:** Pull runs `capture.py` with `SESSION_DIARY_STRICT_EXIT=1`, where digest failures (for example a usage limit), transcript read failures, or diary write failures return exit `3`. Exit `3` is retried on every later pull for up to 48 hours at the same transcript size. The first failed attempt after 48 hours (never a skipped run, such as time offline) checkpoints that size and logs `remote_capture_gave_up` with reason `exit3_48h`. A size change, success, or another failure resets the 48-hour window.
- **Other capture failures:** Retried up to 3 times at the same transcript size (including when capture fails to advance the session offset). On the third failure, pull logs `remote_capture_gave_up`, prints a message, and checkpoints that size. Transcript growth starts a fresh attempt count.

### Threat model and permissions

Remote hosts are trusted like the local machine (your own machines with SSH access). Pull prevents remote files from changing local permissions, writing outside the mirror, or forging diary sections, bounds digest retries, and preserves session offsets.

Mirrors and state directories are `0700`; created files are `0600` under `umask 077`. `rsync` runs with `--no-links` and `--chmod=Du=rwx,Dgo=,Fu=rw,Fgo=`, copying only regular files and directories with private modes, and pull skips non-regular files, symlinks, and transcript names not matching `[A-Za-z0-9_-]+.jsonl`.

## Use with Obsidian

The diary output maps onto Andrej Karpathy's [`llm-wiki` pattern](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) (April 2026):

> *"Obsidian is the IDE; the LLM is the programmer; the wiki is the codebase."*

That setup has three layers: `raw/` (sources), `journal/` (dated daily entries), and `wiki/` (LLM-synthesized cross-referenced pages). This tool produces the `journal/` layer.

### Tier 0: Point a vault at `~/diary/` (zero config)

The diary is plain markdown. Open Obsidian, choose *Open folder as vault*, and select `~/diary`. You get rendered headings, dark mode, mobile sync (via Obsidian Sync or Syncthing), full-text search across sessions, and natural grouping by `## HH:MM — <project>`. This is the cheapest, highest-value integration; the remaining tiers are optional.

### Tier 1: Dataview queries (opt-in frontmatter)

The default metadata footer is a single italics line, which is human-readable rather than Dataview-queryable. `TABLE` views filtered by project, date, or token spend would need YAML frontmatter per session. This is not built in; open an issue if you want an opt-in `SESSION_DIARY_FORMAT=dataview` switch.

### Tier 2: Let Claude Code query the vault during sessions

`recall.sh` surfaces recent diary entries for the current project at `SessionStart`. For mid-session queries across all projects ("what did I do on auth last month?"), install [obsidian-claude-code-mcp](https://github.com/iansinnott/obsidian-claude-code-mcp) to expose your vault to Claude Code as an MCP server so Claude can read and search any note on demand.

### Tier 3: The `wiki/` synthesis layer

For periodic synthesis of `journal/` entries into cross-linked `wiki/` pages (out of scope for this tool), runnable scaffolds include [NicholasSpisak/second-brain](https://github.com/NicholasSpisak/second-brain) and [Ar9av/obsidian-wiki](https://github.com/Ar9av/obsidian-wiki).

## Commands and options

| Command | Options and arguments | Description |
|---|---|---|
| `diary radar` | `--repo PATH_OR_NAME`, `--days N` (default `30`), `--all`, `--json` | Check known repos for uncommitted changes, unpushed commits, and unmerged branches; refresh cache. |
| `diary dismiss` | `<id>` | Hide a radar item until its git fingerprint changes. |
| `diary backfill` | `--projects PATH` (default `~/.claude/projects`), `--archive PATH` (default archive dir), `--host HOST` | Import live and archived transcripts into archive and ledger; refresh radar cache. |
| `diary friction` | `--repo PATH_OR_NAME`, `--days N` (default `30`), `--all`, `--category {guard,classifier,harness,user_reject,cli,other}`, `--noted` | List recurring tool errors ranked by distinct sessions. |
| `diary friction show` | `<sig>` | Show full normalized signature text, occurrences, failed commands, and recoveries. |
| `diary friction note` | `<sig> <text>` or `<sig> --clear` | Set (1 to 300 chars) or clear a user note on a signature. |
| `diary friction mute` | `<sig>` | Suppress hints for a signature while keeping it in reports. |
| `diary friction unmute` | `<sig>` | Re-enable hints for a signature. |
| `diary friction export` | Place `diary friction` filter flags before `export` | Emit JSON lines (`sig_id`, `category`, `sessions`, `count`, `text`, `note`). |
| `diary pull` | `--host HOST` (repeatable), `--seed`, `--all`, `--idle-minutes N` (default `30`), `--dry-run` | Mirror remote transcripts over SSH/rsync and run idle sessions through capture. |

## Environment variables

All user settings are optional:

| Variable | Default | Purpose |
|---|---|---|
| `SESSION_DIARY_LOG` | `~/.claude/logs/claude-session-diary.jsonl` | Structured JSONL hook log path (also receives capture stdout/stderr during `diary pull` when set). |
| `SESSION_DIARY_MODEL` | `claude-haiku-5-5` | Model passed to `claude --model` for the digest. |
| `SESSION_DIARY_METADATA` | `1` | Set to `0` to suppress the metadata footer (session ID is still written when there is a narrative). |
| `SESSION_DIARY_STATE_DIR` | `~/.local/state/claude-session-diary` | Directory for per-session digest checkpoints, ledger DB, hint state, and pull state. |
| `SESSION_DIARY_ARCHIVE_DIR` | `~/.local/share/claude-session-diary/archive` | Private gzip transcript archive directory. |
| `SESSION_DIARY_LEDGER_DB` | `$SESSION_DIARY_STATE_DIR/ledger.db` | Local SQLite ledger path. |
| `SESSION_DIARY_LEDGER` | `1` | Set to `0` to turn off archive, ledger, backfill, radar, friction, and hints (diary digest stays active). |
| `SESSION_DIARY_LOOKBACK_DAYS` | `30` | Days back `recall.py` scans diary files. |
| `SESSION_DIARY_RECALL_LIMIT` | `5` | Max diary entries returned at `SessionStart`. |
| `SESSION_DIARY_RADAR_LIMIT` | `5` | Max radar items appended at `SessionStart`. |
| `SESSION_DIARY_HINTS` | `1` | Set to `0` to disable failure hints and worktree guard notes. |
| `SESSION_DIARY_REMOTES` | empty | Space-separated SSH host aliases for `diary pull`. |
| `SESSION_DIARY_REMOTE_DIR` | `~/.local/share/claude-session-diary/remote` | Mirror root for `diary pull` (one subdirectory per host). |

Internal variables set by the scripts themselves:

- `SESSION_DIARY_HOST`: Set by `diary pull` for capture to append `@<host>` to headings, skip local git slug lookup, and avoid linking remote sessions to local repos. Backfill passes remote status directly for `--projects` files when `--host` is given. Archive replay keeps remote status when the ledger's previous transcript path is under the mirror root; local archive sessions keep their repo links.
- `SESSION_DIARY_ENTRY_TS`: Set by `diary pull` to write entries under the transcript's last timestamp in local time.
- `SESSION_DIARY_STRICT_EXIT`: Set to `1` by `diary pull` so `capture.py` exits `3` on read, digest, or diary-write failures instead of failing open with `0`.
- `CLAUDE_SESSION_DIARY_DIGESTING`: Set to `1` around the nested `claude -p` call as a recursion guard.

## File locations

| Path | Permissions | Contents |
|---|---|---|
| `~/diary/YYYY-MM-DD.md` | `0700` dir, `0600` new files | Daily markdown diary entries. |
| `~/.claude/logs/claude-session-diary.jsonl` | `0600` new files | Structured JSONL hook logs. |
| `~/.local/state/claude-session-diary/<session-id>.json` | `0700` dir, `0600` files | Per-session digest byte offset and last 5 entries (pruned after 30 days). |
| `~/.local/state/claude-session-diary/ledger.db` | `0600` | Local SQLite ledger (WAL mode). |
| `~/.local/state/claude-session-diary/hints/<session-id>.json` | `0700` dir, `0600` files | Per-session hinted signature IDs plus `<session-id>.lock` (pruned after 7 days). |
| `~/.local/state/claude-session-diary/remote-pull/state.json` | `0700` dir, `0600` files | Pull checkpoints, retry counters, and `lock`. |
| `~/.local/share/claude-session-diary/archive/<project>/<session-id>.jsonl.gz` | `0700` new dirs, `0600` files | Compressed copies of session transcripts. |
| `~/.local/share/claude-session-diary/remote/<host>/<project>/<session-id>.jsonl` | `0700` dirs, `0600` files | Local mirrors of pulled remote transcripts. |

## Design notes, testing, and layout

### Design notes

- **Fire-and-forget:** `capture.sh` returns immediately so Claude Code can shut down. The digest runs in a detached subprocess (`nohup`, plus `setsid` where available).
- **Recursion guard:** The digest runs `claude -p` with `--setting-sources ""`, so your hooks are not loaded for it. As a second safeguard, `capture.py` checks `$CLAUDE_SESSION_DIARY_DIGESTING` and exits early so a nested call cannot loop.
- **Fail open:** Every failure path logs and continues so a failing hook never loses data or blocks a session.
- **Private by default:** Hooks run with `umask 077`, keeping new diary files, state files, and logs readable only by you. Existing files retain their permissions. Session state files untouched for 30 days are deleted.
- **Parallel sessions:** Each append to a daily file acquires an exclusive file lock (`fcntl.flock`), so sessions ending at the same time cannot duplicate the day header or interleave text.
- **Standard library only:** No `pip install` step, keeping the codebase small to audit and drop into any environment.

### Testing and contributing

```bash
cd ~/projects/claude-session-diary
python3 -m pytest -q
```

The test suite needs only Python and git. It covers diary file shape, fail-open behavior, `capture.main()` wire-up, transcript condensation and extraction, secret redaction, ledger schema and migrations, radar checks against temporary git repositories, remote pull behavior, friction signatures and recoveries, and the hint hook. Tests never call the `claude` CLI or touch your real diary, state, or archive directories. CI runs the suite on Python 3.10 and 3.12 for every push and pull request.

To contribute, open an issue or pull request against `main`. Keep the code standard-library only, keep every hook fail-open, and add a test with each change.

### Repository layout

```
capture.sh        # SessionEnd/PreCompact hook entrypoint (fire-and-forget wrapper)
capture.py        # Digest pipeline: transcript to Haiku narrative plus metadata footer, then ledger
diary.py          # Append-only writer for ~/diary/YYYY-MM-DD.md
metadata.py       # Transcript JSONL to token, duration, and tool stats
recall.sh         # OPTIONAL SessionStart hook entrypoint
recall.py         # Project-scoped diary entries and radar items as additionalContext
archive.py        # Private gzip archive of transcripts
extract.py        # Deterministic transcript extraction: git actions, edits, tool errors, redaction
ledger.py         # SQLite ledger: schema, ingestion, friction queries, notes
radar.py          # Unfinished-work checks (uncommitted, unpushed, not merged) and radar cache
remote.py         # SSH/rsync transcript mirroring and pull state machine
state_paths.py    # Shared state directory resolver
cli.py            # The diary command: pull, radar, dismiss, backfill, friction
diary             # Executable wrapper for cli.py
hint.sh           # OPTIONAL PostToolUseFailure hook entrypoint
hint.py           # Looks up a failing call's signature and returns the user's note
docs/v2/          # Historical design notes for the ledger, radar, and friction slices
tests/            # pytest suite
settings.json.example
```

No dependencies beyond the Python standard library and the `claude` CLI.
