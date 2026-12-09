#!/usr/bin/env python3
"""Optional, read-only friction lookup for PostToolUseFailure. Always fail open."""
from __future__ import annotations

import time

_STARTED = time.monotonic()

import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import tempfile
from contextlib import closing

from extract import error_signature
import ledger


def _expired(signum, frame):
    raise TimeoutError("hint budget expired")


def _claim(session_id, sig_id, deadline):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        return False
    state = os.environ.get("SESSION_DIARY_STATE_DIR")
    if state is None:
        from capture import STATE_DIR
        state = STATE_DIR
    directory = Path(state) / "hints"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cutoff = time.time() - 7 * 86400
    for path in directory.glob("*.json"):
        if time.monotonic() >= deadline:
            return False
        try:
            if not path.is_symlink() and path.stat().st_mtime < cutoff:
                path.unlink()
                path.with_suffix(".lock").unlink(missing_ok=True)
        except FileNotFoundError:
            pass
    path = directory / (session_id + ".json")
    # Lock a stable inode: replacing the JSON file must not replace the lock.
    fd = os.open(directory / (session_id + ".lock"),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(lock.fileno(), 0o600)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd) as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen = json.load(fh)
        except (FileNotFoundError, ValueError, UnicodeError):
            seen = []
        if not isinstance(seen, list):
            seen = []
        if sig_id in seen:
            return False
        payload = json.dumps([*seen, sig_id])
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=directory, prefix=".claim-", delete=False) as fh:
                temporary = fh.name
                fh.write(payload)
            if time.monotonic() >= deadline:
                return False
            os.replace(temporary, path)
            return True
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass


def context(event, deadline):
    if not isinstance(event, dict):
        return None
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    signature = error_signature(event.get("error"), event.get("tool_name"), event.get("tool_input"))
    if signature is None or not ledger.ledger_path().is_file():
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    with closing(sqlite3.connect(ledger.ledger_path().resolve().as_uri() + "?mode=ro",
                                 uri=True, timeout=remaining)) as conn:
        conn.row_factory = sqlite3.Row
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
        item = ledger.hint_for(conn, signature["sig_id"], session_id)
    if item is None or time.monotonic() >= deadline:
        return None
    text = f"Diary (seen in {item['sessions']} earlier sessions): {item['note']}"
    return text if _claim(session_id, signature["sig_id"], deadline) else None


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
        text = context(json.load(sys.stdin), deadline)
        if text and time.monotonic() < deadline:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PostToolUseFailure", "additionalContext": text}}))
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
