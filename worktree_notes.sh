#!/bin/bash
# OPTIONAL PostToolUse EnterWorktree hook: inject worktree guard notes.
set -u
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG="${SESSION_DIARY_LOG:-$HOME/.claude/logs/claude-session-diary.jsonl}"
mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
{ : >>"$LOG"; } 2>/dev/null || LOG=/dev/null
exec python3 "$SCRIPT_DIR/worktree_notes.py" 2>>"$LOG"
