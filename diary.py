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
import sys
from pathlib import Path


def _log(event: str, **fields) -> None:
    record = {"ts": _dt.datetime.now().isoformat(timespec="seconds"), "event": event}
    record.update(fields)
    sys.stderr.write(json.dumps(record) + "\n")
    sys.stderr.flush()


def append_entry(slug: str, narrative: str, diary_dir: Path | None = None) -> None:
    """Append a session narrative to today's diary file.

    No-op when narrative is empty/whitespace. Any exception is caught and
    logged as `diary_failed`; never re-raised.
    """
    try:
        if not narrative or not narrative.strip():
            return
        if diary_dir is None:
            diary_dir = Path.home() / "diary"
        diary_dir.mkdir(parents=True, exist_ok=True)

        today = _dt.date.today().isoformat()
        path = diary_dir / f"{today}.md"
        timestamp = _dt.datetime.now().strftime("%H:%M")

        is_new = not path.exists() or path.stat().st_size == 0
        with path.open("a", encoding="utf-8") as fh:
            if is_new:
                fh.write(f"# {today}\n")
            fh.write(f"\n## {timestamp} — {slug}\n\n{narrative.strip()}\n")
        _log("diary_appended", slug=slug, path=str(path))
    except Exception as e:
        _log("diary_failed", slug=slug, err=str(e)[:300])
