#!/usr/bin/env python3
"""Append per-session narratives to a daily markdown diary.

Called from capture.py at SessionEnd after the Haiku digest produces a short
prose summary. Fails open on every error path — never blocks the live capture
pipeline.

Diary layout: ~/diary/YYYY-MM-DD.md, with one ## section per session.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sys
from pathlib import Path

try:
    import fcntl
except ImportError:  # not POSIX: write without a lock
    fcntl = None


def _log(event: str, **fields) -> None:
    record = {"ts": _dt.datetime.now().isoformat(timespec="seconds"), "event": event}
    record.update(fields)
    sys.stderr.write(json.dumps(record) + "\n")
    sys.stderr.flush()


def append_entry(slug: str, narrative: str, diary_dir: Path | None = None) -> bool:
    """Append a session narrative to today's diary file.

    No-op when narrative is empty/whitespace. Any exception is caught and
    logged as `diary_failed`; never re-raised. Returns False only when the
    write failed.
    """
    try:
        if not narrative:
            return True
        narrative = "".join(ch for ch in narrative if ch == "\n" or ch.isprintable())
        narrative = "\n".join(re.sub(r"^[\s#]+", "", line).strip() if line.strip().startswith("#") else line
                              for line in narrative.split("\n"))
        if not narrative.strip():
            return True
        if diary_dir is None:
            diary_dir = Path.home() / "diary"
        diary_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        today = _dt.date.today().isoformat()
        path = diary_dir / f"{today}.md"
        timestamp = _dt.datetime.now().strftime("%H:%M")
        entry_ts = os.environ.get("SESSION_DIARY_ENTRY_TS")
        if entry_ts:
            try:
                # Normalize for Python 3.10's fractional-second parser.
                entry_ts = re.sub(r"(\d{2}:\d{2}:\d{2})\.(\d+)",
                                  lambda match: match[1] + "." + (match[2] + "000000")[:6], entry_ts)
                local = _dt.datetime.fromisoformat(
                    entry_ts.removesuffix("Z") + ("+00:00" if entry_ts.endswith("Z") else "")
                ).astimezone()
                today = local.date().isoformat()
                timestamp = local.strftime("%H:%M")
                path = diary_dir / f"{today}.md"
            except (ValueError, OverflowError, OSError):
                pass
        host = os.environ.get("SESSION_DIARY_HOST", "").strip()
        if host:
            slug = f"{slug} @{host}"

        section = f"\n## {timestamp} — {slug}\n\n{narrative.strip()}\n"
        with path.open("a", encoding="utf-8") as fh:
            if fcntl:
                fcntl.flock(fh, fcntl.LOCK_EX)
            # Check for the day header under the lock, then write in one go.
            if fh.seek(0, 2) == 0:
                section = f"# {today}\n" + section
            fh.write(section)
            fh.flush()
        _log("diary_appended", slug=slug, path=str(path))
        return True
    except Exception as e:
        _log("diary_failed", slug=slug, err=str(e)[:300])
        return False
