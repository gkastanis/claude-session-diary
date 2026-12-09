"""Read-only worktree guard notes, shared by the startup and entry hooks."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import time

import ledger


HEADER = "Diary notes for worktree sessions (from earlier refusals by the worktree guard):"
PREFIX = "This session is isolated in the worktree"


def is_worktree(cwd) -> bool:
    try:
        parts = Path(os.path.normpath(cwd)).parts
        return any(parts[i:i + 2] == (".claude", "worktrees")
                   and parts[i + 2] != ".." for i in range(len(parts) - 2))
    except Exception:
        return False


def worktree_context(cwd, deadline) -> str | None:
    """Return complete note lines within the character and query budgets."""
    try:
        if not is_worktree(cwd):
            return None
        path = ledger.ledger_path()
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not path.is_file():
            return None
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=remaining)) as conn:
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
            rows = conn.execute("""SELECT s.note FROM signature s
                LEFT JOIN event e ON e.ref=s.sig_id AND e.kind='tool_error'
                WHERE s.category='guard' AND substr(s.text, 1, ?) = ?
                AND s.muted=0 AND trim(coalesce(s.note, '')) != ''
                GROUP BY s.sig_id
                ORDER BY count(DISTINCT e.session_id) DESC, s.sig_id""",
                (len(PREFIX), PREFIX))
            lines, seen = [HEADER], set()
            length = len(HEADER)
            for (note,) in rows:
                if time.monotonic() >= deadline:
                    return None
                if note in seen:
                    continue
                seen.add(note)
                # Keep each annotation on one line, including multiline notes.
                line = "- " + " ".join(note.splitlines())
                if length + 1 + len(line) > 1500:
                    continue
                lines.append(line)
                length += 1 + len(line)
        if len(lines) > 1 and time.monotonic() < deadline:
            return "\n".join(lines)
    except Exception:
        pass
    return None


def session_context(event, cwd, deadline) -> str | None:
    """Claim this session's notes once, before the caller emits them."""
    try:
        if (os.environ.get("SESSION_DIARY_LEDGER", "1") == "0"
                or os.environ.get("SESSION_DIARY_HINTS", "1") == "0"):
            return None
        session_id = event.get("session_id")
        if not isinstance(session_id, str):
            return None
        text = worktree_context(cwd, deadline)
        if not text or time.monotonic() >= deadline:
            return None
        from hint import _claim
        # Compaction can drop the notes from context, so a SessionStart after
        # compaction shows them again; otherwise once per session.
        if (not _claim(session_id, "worktree-notes", deadline)
                and event.get("source") != "compact"):
            return None
        return text
    except Exception:
        return None


def log_shown(event, text, hook_name) -> None:
    """Record exposure after output, without ever failing a hook."""
    try:
        path = Path(os.environ.get("SESSION_DIARY_LOG", str(
            Path.home() / ".claude/logs/claude-session-diary.jsonl")))
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": dt.datetime.now().isoformat(timespec="seconds"),
                  "event": "worktree_notes_shown", "session_id": event.get("session_id"),
                  "count": len(text.splitlines()) - 1, "hook": hook_name}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception:
        pass
