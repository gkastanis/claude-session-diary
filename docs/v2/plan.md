# v2 slice 1: transcript archive, evidence ledger, loose-end radar

Status: built, under review, 2026-11-27.

## Why

v1 keeps a 1-3 sentence summary per session and throws the evidence away.
Two independent design reviews (Codex, Gemini) both proposed the same core
for v2: keep a local record of what actually happened (tool calls, results,
commits, pushes), and build views on top of it. A scan of the local
transcripts also showed that Claude Code deletes them after 30 days by
default, so the evidence was being lost anyway. `cleanupPeriodDays` is now
365 as a stopgap.

Slice 1 ships the foundation and one view: a radar of unfinished work
(uncommitted changes, unpushed commits, branches never merged), each item
linked to the session that left it behind. No model calls in this slice.

## What the user sees

    $ diary radar
    claude-session-diary  v2      3 commits not pushed      last: 2026-11-27 17:40  session a8cc7090
    my-module             feat-x  uncommitted: 4 files      last: 2026-11-21 00:28  session 5d1e...
    website               main    branch fix-y not merged    last: 2026-11-16 12:53  session 77ab...

and at SessionStart in a repo with loose ends, up to 5 lines of the same,
added to the model's context next to the recent diary entries.

`diary dismiss <id>` hides an item until its git state changes.

## Modules (each one job, stdlib only)

| Module | Job | Interface |
|---|---|---|
| `archive.py` | Copy a transcript, gzipped, to the archive dir. Idempotent (skip when the archive is newer than the source). | `archive(transcript_path, session_id) -> Path or None` |
| `ledger.py` | SQLite store at `$SESSION_DIARY_STATE_DIR/ledger.db` (0600, WAL). Owns the schema and all SQL. | `open_ledger()`, `upsert_session(...)`, `add_events(...)`, `repos()`, `dismiss(...)` |
| `extract.py` | Read one transcript (or a byte range) and return plain dicts: session facts and git-relevant events. Deterministic, no model. | `extract(path, start=0, end=None) -> {"session": {...}, "events": [...]}` |
| `radar.py` | For each repo the ledger knows, check live git state and return loose ends with their last session. Eight parallel workers, per-call timeouts, optional scan budget. | `loose_ends(ledger, repo=None, budget_s=...) -> [dict]` |
| `cli.py` + `diary` | `diary radar`, `diary dismiss`, `diary backfill`. | argv |

`capture.py` (existing) calls archive, extract and ledger after the diary
write; any failure there is logged and never blocks the diary.
`recall.py` (existing) appends the radar lines for the current repo.

## Core data (the primitive)

A session row and its events are the evidence. Computed loose ends are
stored in a replaceable cache for SessionStart.

    session: session_id, repo_key, repo_name, cwd, git_branch, entrypoint,
             first_ts, last_ts, transcript_path, archive_path, diary_ts
    event:   session_id, ts, kind, repo_key, branch, ref, detail, ok
             kind in: commit, push, branch_create, checkout, mr_create,
                      mr_merge, file_edit
    dismissal: repo_key, kind, ref, git_fingerprint, ts
    radar_cache: repo_key, item_id, kind, branch, worktree, text, last_ts,
                 session_id, fingerprint, checked_at

`repo_key` is the canonical repo identity: `git rev-parse --git-common-dir`
resolved to an absolute path (worktrees of one repo share it). The repo row
stores common_dir and origin_url separately, so origin changes keep identity
stable. Old origin-based keys migrate on ledger writes. This fixes v1's basename collisions for the
ledger without changing the diary slug.

Event sources, in order of trust: the record's own `cwd` and `gitBranch`
fields; Bash tool calls whose command starts with git, glab or gh, paired
with their tool_result (`ok` = not is_error); Edit and Write `file_path`.
Commit SHAs come from the tool result text (`[branch abc1234]`). Quiet
commits (`git commit -q`) print no such marker, so their ref stays empty.
Unquoted redirection operators and targets, including `2>&1`, are removed
before detail construction and ref parsing.

## What runs when

- SessionEnd and PreCompact (existing hook, background): archive, extract
  the new byte range (same snapshot boundary as the digest), write the
  ledger, then recompute loose ends for touched repos and atomically replace
  each repo's cache rows. Git calls retain two-second timeouts.
- SessionStart (existing optional hook): read cached items for the current
  repo and drop matching dismissals, then refresh only the current worktree's
  uncommitted item with at most one live `git --no-optional-locks status
  --porcelain` call. Resolve common directory, branch and HEAD from local
  git metadata without git calls, including linked worktrees and nested cwd.
  Keep the 300 ms guard across identity, read-only SQLite and status; retain
  cached items on status timeout. Show cache freshness once in the header,
  such as `Loose ends in this repo (ledger, checked 2026-11-27 19:40):`.
  If there is no cached timestamp, show `checked unknown`.
  Whole recall process target: under about 150 ms typical.
- On demand: `diary radar` checks all repos live with eight parallel workers
  and refreshes their caches. Default: last session within 30 days;
  `--days N` changes the window, `--all` includes older items. `--repo PATH`
  scopes either view. When items are hidden, print
  `N more older than 30 days (diary radar --all)` (using the selected days).
  Order everywhere: last_ts newest first, then kind, then branch. SessionStart
  takes the first N in that order.
- `diary backfill` ingests every transcript still in `~/.claude/projects`
  and every archived one, then refreshes the cache for all known repos.

## Configuration

| Var | Default |
|---|---|
| `SESSION_DIARY_ARCHIVE_DIR` | `~/.local/share/claude-session-diary/archive` (set to `/mnt/storage1/...` locally) |
| `SESSION_DIARY_LEDGER` | `1` (`0` turns archive, ledger and radar off) |
| `SESSION_DIARY_RADAR_LIMIT` | `5` lines at SessionStart |

## Out of scope for slice 1

Scars (error then recovery), `diary why`, telemetry, "waiting for MR X"
triggers parsed from prose (needs a model), other agent CLIs, deploying to
the live copy in `~/.claude/scripts/session-memory`.

## Verification

- Unit tests per module, with fixture transcripts (no real data in the repo).
- Backfill over the 122 real local transcripts: report counts of sessions,
  events by kind, repos, and loose ends; spot-check 5 loose ends against
  `git` by hand.
- Timing target: 300 ms SessionStart guard, whole recall process under about
  150 ms typical. Temporary fixture measurement after the second fix round:
  six worktrees with populated cache, 20 fresh recall processes, median
  70.3 ms (64.2-80.3 ms), identical output. Eight-repo live scan: 159.8 ms
  serial versus 85.4 ms parallel. Real-repo performance needs local checking.
- Independent review (Opus reviewer) before merge.

## Build

Codex (workspace-write, medium effort) builds on branch `v2` from this
plan; Claude reviews, runs the real backfill, and reports.

## Fix round: slice 1

- R1, R2, F8: strip heredoc bodies, then tokenize whole commands with shlex.
  Respect quoted separators and keep only pipeline left sides. Skip leading
  assignments and git/gh/glab global options. Expand home/environment paths
  for cd; bare cd and cd - retain the previous cwd. Record glab API POST MR
  creation and PUT MR merge calls, preferring result JSON web_url.
  Missing tool results still produce no Bash evidence.
- R8: store only matched subcommands, shlex.join then truncate to 300, with
  URL credentials and --token/-t/PRIVATE-TOKEN:/Authorization: values
  redacted. This is targeted redaction, not general secret detection.
- R3, R4, F3: common-dir identity, origin_url metadata, ref checks through
  --git-dir, live worktree enumeration. Status checks observed worktrees by
  cwd prefix, with main-checkout fallback; non-main items show paths.
- F1, F2: only evidence-backed branches are checked for commits reachable
  from no remote ref (rev-list --count refs/heads/<b> --not --remotes).
  No separate no_upstream item; singular is "1 commit not pushed".
- R5: suppress not_merged for gone upstreams, successful MR merge evidence,
  and patch-equivalent branches (git cherry, within the shared budget).
- R6, R7, R10: abandon status items when identity checks exhaust the
  deadline, share recall's deadline with repo lookup and SQLite, and use
  --no-optional-locks status.
- F4, F5, F6, F7: colliding names show paths with home as ~, detached HEAD
  displays (detached), common dirs under the OS temp directory are skipped.
  Status wording: "uncommitted: 4 changed, 2 untracked",
  "88 untracked files", or "uncommitted: 4 files".
- R9: chmod only archive directories this invocation created; preserve
  existing mount/directory permissions.
- Additional confirmed checks: resolve all event identities before ingest's
  write transaction; use transcript filename IDs for extraction and ingest,
  including mixed/resumed record IDs.
- Regression fixtures use temporary repositories and transcripts only.
  Production temp-repo exclusion is separately tested; other radar fixtures
  place the configured OS temp root away from fixture repositories.

## Second fix round

- P1: cache schema, background refresh for touched repos, full refresh after
  backfill, read-only cached recall with one current-worktree status call,
  freshness header and deterministic ordering.
- P2: eight parallel live repo checks, cache refresh from CLI, default
  30-day session window, --days and --all, hidden-older-items footer.
- P3: remove shell redirection operators and targets before detail/ref
  parsing; document empty refs for quiet commits.
- Verification uses temporary repositories and transcripts only, including
  subprocess counting, parallel workers, cache replacement rollback,
  dismissal matching, age filtering and redirection extraction.

## Third fix round

- Unpushed feature branches share the not-merged patch-equivalence helper and
  suppress gone upstreams and successful MR merge evidence.
- Per-repo scans return completeness. Failed git calls, deadline expiry, slow
  worktree enumeration, or unavailable repository paths preserve cached rows and
  freshness. Scoped refreshes submit only selected repositories.
- Refresh timestamps are captured before scanning. Replacement transactions
  reject older results and update repo.radar_checked_at on every complete scan,
  including clean scans with no rows. SessionStart uses this timestamp.
- Resolve recorded cwd paths before matching worktrees. Dismissal searches live
  radar, radar_cache, then the live current worktree, including unseen worktrees.
- Expand home/environment variables in git -C just as for cd; parse env VAR=x git.
  Redact embedded Authorization/PRIVATE-TOKEN headers, token options, and URL
  query tokens from stored command details.
- Unknown ledger repositories return before SessionStart's live git status.
- Regression coverage uses temporary repositories, transcripts, and databases for
  merge suppressions, incomplete scans, stale refreshes, clean freshness, cwd
  aliases, unseen-worktree dismissal, shell extraction, and embedded secrets.
