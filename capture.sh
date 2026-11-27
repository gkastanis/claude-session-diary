#!/bin/bash
# SessionEnd and PreCompact hook entrypoint for claude-session-diary.
#
# Spawns the digester in the background and exits immediately so Claude Code
# can shut down without waiting on the Haiku call.
#
# Log path is configurable via $SESSION_DIARY_LOG (default:
# ~/.claude/logs/claude-session-diary.jsonl).
set -u
# Diary, state and log hold session content: keep new files private.
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG="${SESSION_DIARY_LOG:-$HOME/.claude/logs/claude-session-diary.jsonl}"

mkdir -p "$(dirname "$LOG")" 2>/dev/null || true

# Buffer the entire hook event JSON so the parent fd can close.
INPUT=$(cat)

# Fire-and-forget: nohup keeps it alive after this shell exits; setsid detaches
# from the controlling terminal where it exists (not on stock macOS).
DETACH=""
command -v setsid >/dev/null 2>&1 && DETACH="setsid"
# If the log cannot be opened, still run the digest.
{ : >>"$LOG"; } 2>/dev/null || LOG=/dev/null
echo "$INPUT" | nohup $DETACH python3 "$SCRIPT_DIR/capture.py" >>"$LOG" 2>&1 &
disown

# Tell Claude Code it can stop normally.
echo '{"continue": true, "suppressOutput": true}'
