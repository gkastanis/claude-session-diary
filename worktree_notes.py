#!/usr/bin/env python3
"""Optional EnterWorktree PostToolUse hook. Always fail open."""
from __future__ import annotations

import time
_STARTED = time.monotonic()
import json
import os
import signal
import sys

from guard_notes import is_worktree, session_context, log_shown
from hint import _expired


def _response_path(value):
    if isinstance(value, str):
        return value if "/.claude/worktrees/" in value else None
    if isinstance(value, dict):
        for child in value.values():
            path = _response_path(child)
            if path:
                return path
    return None


def context(event, deadline):
    if not isinstance(event, dict):
        return None
    cwd = event.get("cwd")
    if not is_worktree(cwd):
        cwd = (_response_path(event.get("tool_response"))
               or _response_path(event.get("tool_input"))
               or "/.claude/worktrees/entered")
    return session_context(event, cwd, deadline)


def main():
    if (os.environ.get("SESSION_DIARY_LEDGER", "1") == "0"
            or os.environ.get("SESSION_DIARY_HINTS", "1") == "0"):
        return 0
    # Count module imports too when invoked as the hook; imported callers get
    # their own budget. Reserve 20 ms for interpreter and shell startup.
    started = _STARTED if __name__ == "__main__" else time.monotonic()
    deadline = started + (0.13 if __name__ == "__main__" else 0.15)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 0
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    try:
        signal.signal(signal.SIGALRM, _expired)
        signal.setitimer(signal.ITIMER_REAL, remaining)
        event = json.load(sys.stdin)
        text = context(event, deadline)
        if text and time.monotonic() < deadline:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PostToolUse", "additionalContext": text}}), flush=True)
            log_shown(event, text, "PostToolUse")
    except Exception:
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0]:
            signal.setitimer(signal.ITIMER_REAL,
                             max(0.001, previous_timer[0] - (time.monotonic() - started)),
                             previous_timer[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
