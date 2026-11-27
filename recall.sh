#!/bin/bash
# OPTIONAL SessionStart hook: surfaces recent diary entries for the current
# project as context for the model.
#
# Install only if you want previous diary entries injected into SessionStart
# context. The capture hook (SessionEnd → diary write) works fine without this.
#
# Log path is configurable via $SESSION_DIARY_LOG (default:
# ~/.claude/logs/claude-session-diary.jsonl).
set -u
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG="${SESSION_DIARY_LOG:-$HOME/.claude/logs/claude-session-diary.jsonl}"

mkdir -p "$(dirname "$LOG")" 2>/dev/null || true

# recall.py writes the hook response (JSON) to stdout. Errors go to the log.
{ : >>"$LOG"; } 2>/dev/null || LOG=/dev/null
python3 "$SCRIPT_DIR/recall.py" 2>>"$LOG"
