# v2 slice 2: friction ledger (recurring tool failures and user notes)

Status: built, under review

## Why

Both v2 design reviews proposed learning from mistakes already paid for
("scars"). A scan of the 123 local transcripts found 1,155 failed tool calls in
164 distinct error signatures; 29 signatures recur in 3 or more sessions and
cover 915 of the failures. The recurring ones are mostly environment walls,
not tool quirks: the worktree-isolation guard refusing compound git commands
(about 10 variants, 11+ sessions), edit-before-read (14 sessions), project
hooks blocking `rm -rf`, auto-mode classifier denials, and zsh rejecting
`[ a == b ]` ("(eval): == not found"), which only shows up when failures are
grouped by error text rather than by tool.

Each session rediscovers these. Slice 2 records them deterministically, shows
the user a ranked report so the cause can be fixed once (a CLAUDE.md line, a
guard message, a skill), and optionally gives an agent a user-written note
at the moment it hits a known wall. Automatic recoveries are similar successes,
not verified fixes, and never drive hints.

The later user-measured real backfill contained 409 signatures, 846 tool-error
events and 416 recoveries. Only 161 of 807 Bash recoveries shared at least 40%
of command tokens. This fix round therefore narrows recovery matching and uses
user notes exclusively for hints. Those measurements are supplied evidence,
not a backfill rerun by this fix round.

## What the user sees

    $ diary friction
    sig       sessions  count  last              category     note  error
    3f2a91c0        11     81  2026-11-27 18:02  guard        *     This session is isolated...
              note: Run git as a plain command from the worktree.
    9b10e2d4        14     49  2026-11-26 12:40  harness            File has not been read yet...
              next similar success: Read /project/file

Each signature shows `note:` when present, otherwise `next similar success:`
when a recovery exists, otherwise no extra line. A `*` marks noted signatures.
Report text truncates on word boundaries. `diary friction show <sig>` prints
full normalized text, occurrences, and failing commands, with the note or
recorded similar successes. Existing signature IDs still hash the first 140
normalized characters; re-ingestion fills full text while keeping notes/mutes.

`diary friction note <sig> "text"` sets a nonblank user note (max 300 characters).
`diary friction note <sig> --clear` removes it. `diary friction --noted` filters
the report to noted signatures. `diary friction export` prints JSON lines with
exactly `{sig_id, category, sessions, count, text, note}` for scripting; absent
notes are null. It uses the report's filters and ordering; use `--all export`
when drafting notes across all history. `mute|unmute <sig>` controls hints.

The optional PostToolUseFailure hook supplies the exact text:

    Diary (seen in 11 earlier sessions): Run git as a plain command from the worktree.

Hints require a note, at least two distinct sessions other than the current
session, category other than `user_reject`, and an unmuted signature. Automatic
recoveries never supply hints. The existing JSON shape and once-per-signature
per-session rule remain. The full note is included after the prefix.

## Core data

New event kind `tool_error` in the existing `event` table plus a `signature`
table:

    tool_error event: session_id, ts, kind='tool_error', repo_key, cwd,
                      branch, ref=<sig id>, detail=<redacted error line>, ok=0
    signature: sig_id, text (normalized), category, first_ts, last_ts, muted, note TEXT
    recovery:  sig_id, session_id, ts, tool, command (redacted, 200 chars)

- Signature: the first meaningful line of the error. For Bash results that
  start with "Exit code N", the first following line that looks like an error;
  if there is none, no signature (generic non-zero exits are not friction).
  Redacted before normalization, then normalized by stripping ANSI codes,
  paths, SHAs, numbers and excess whitespace, capped at 1000 characters.
  sig_id = first 8 hex of sha1(the full normalized text). Display truncation is
  independent of the signature hash. A header-only hook error also includes
  the next non-blank reason line.
- Category, deterministic: `guard` (PreToolUse hook errors, worktree isolation,
  auto mode classifier, built-in safety checks), `harness` (`<tool_use_error>`),
  `user_reject` (the user declined the tool use), `cli` (exit code plus error
  line), `other`.
- Recovery: within the next 5 tool calls of the same session, choose the next
  successful result after the failure. Bash requires Bash, the same first
  binary after shell wrapper handling, and token Jaccard >= 0.4. Tokens are
  regex `[\w./-]{3,}` and the module constant is
  `extract.RECOVERY_JACCARD_THRESHOLD`. File tools accept any successful tool
  targeting the same nonempty `file_path`, recording the first result (for
  example, Edit X failing then Read X succeeding). Otherwise no recovery.
  Non-Bash commands store and display only `<Tool> <file_path>`, never JSON.
  Both calls and results must be inside the extracted byte range.
- Migration: add nullable `signature.note TEXT` to previous-round ledgers
  without replacing their data. Notes and mutes survive repeated ingestion.
  Existing friction rows are removed during the schema upgrade and rebuilt
  from source transcripts with `diary backfill`. Notes and mutes are preserved
  and reattached only for an unambiguous normalized-prefix match.
- Redaction: reuse extract.py's secret redaction for error lines and commands.

## What runs when

- SessionEnd and PreCompact (existing): extract adds tool_error events and
  recoveries for the new byte range. No new hook needed for the report.
- On demand: `diary friction [--days 30] [--category C] [--repo PATH]`,
  `diary friction [--noted] show <sig>`, `diary friction mute|unmute <sig>`,
  `diary friction note <sig> "text"|--clear`, `diary friction export`;
  `diary backfill` fills it for old transcripts.
- Optional PostToolUseFailure hook (`hint.sh`): reads the error, computes the
  signature, looks it up read-only (150 ms budget, fail open), and adds a hint
  only when: seen in 2 or more other sessions, a user note exists, category is
  not `user_reject`, not muted, and not already hinted for this signature in
  this session. Missing the note migration fails open until a normal ledger
  open performs it. Note limit is 300 characters, with the hint prefix added.

## Out of scope

Proposing CLAUDE.md or skill patches automatically (the report is the input
for the user), model-written lessons, PreToolUse prediction, user-correction
mining beyond the `user_reject` category, deploying to the live copy.

## Verification

- Temporary fixture tests for signatures, categories, Jaccard boundary,
  cross-tool file recovery, no-recovery cases, JSON suppression, redaction,
  note set/clear/length, note-only hints and exact text, export/filtering,
  word-boundary truncation, full text, and previous-round migration.
- Real backfill into a scratch ledger: signature counts against the prototype
  scan (164 signatures, 29 recurring); hand-check the top 15 signatures and
  their recoveries for precision.
- Count how many failures in the last 30 days would have produced a hint.
- Hint hook latency, measured.
- Opus reviewer before merge.

### Friction schema upgrade (round 2)

Signatures hash the full redacted, normalized error text, capped at 1000
characters. The report truncates its display independently. Hook headers retain
closing punctuation and include the next non-blank reason line.

On the first open of an older friction ledger, the upgrade removes all
`tool_error` events and recoveries, including legacy non-Bash tool-input JSON.
Unannotated signatures are removed. Notes and mutes are retained separately,
with their old normalized text prefix, and the ledger is marked for rebuilding.
The upgrade prints a request to run `diary backfill`. No source transcripts or
non-friction events are removed.

Run `diary backfill` with the usual projects and archive locations. After a
successful full pass, a retained note or mute is attached only when exactly one
rebuilt signature matches its old text prefix. Matching is deferred until the
whole pass finishes so that a later collision cannot attach a note to the wrong
error. Ambiguous or missing matches, and conflicting notes, remain preserved under their old signature
and in `friction_annotation` for manual resolution; they do not produce hints
without rebuilt occurrences. A failed backfill leaves the rebuild flag set.
Backfill can be repeated safely.

Commands, error detail, and signature text share secret redaction. Secret
assignments, credential options, password arguments for supported tools,
credential headers, URL credentials, and recognizable token prefixes are
removed before persistence and before signature hashing. This is deterministic
redaction, not a guarantee that arbitrary free-form secrets can be recognized.

Hint claims serialize to a private temporary file and publish with
`os.replace` after the final deadline check. A stable per-session lock prevents
concurrent claims across replacement. Invalid JSON state is treated as empty.
