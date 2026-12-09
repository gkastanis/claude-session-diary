#!/usr/bin/env python3
"""SessionStart recall: surfaces recent diary entries for the current project.

Reads the SessionStart hook event from stdin, resolves the project slug from
the working directory, scans the last 30 days of diary files at ~/diary/, and
emits the most recent K entries matching this project's slug as
additionalContext for the model.

The diary file is user-scoped (one file per day, all projects mixed). Recall
filters by slug so SessionStart context stays focused on the current repo.

Fails open: any error path emits no context and exits 0 — must never
block session start.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import subprocess
import time
import sys
from pathlib import Path

def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


LOOKBACK_DAYS = _env_int("SESSION_DIARY_LOOKBACK_DAYS", 30)
MAX_ENTRIES = _env_int("SESSION_DIARY_RECALL_LIMIT", 5)

# Matches a section header line: "## HH:MM — slug"
SECTION_RE = re.compile(r"^## (\d{2}:\d{2}) — (.+)$")
# capture.py tags entries written at PreCompact; they still belong to the slug.
PRECOMPACT_SUFFIX = " (before compact)"


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "unknown"


def resolve_project_slug(cwd: str) -> str:
    cwd_path = Path(cwd) if cwd else Path.cwd()
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd_path), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=2,
        )
        if result.returncode == 0:
            return slugify(Path(result.stdout.strip()).name)
    except Exception:
        pass
    return slugify(cwd_path.name)


def emit(message: str | None) -> None:
    # additionalContext reaches the model; a top-level systemMessage is only
    # shown to the user (checked live with claude -p, 2026-11-27).
    out = {"continue": True, "suppressOutput": True}
    if message:
        out["hookSpecificOutput"] = {"hookEventName": "SessionStart", "additionalContext": message}
    sys.stdout.write(json.dumps(out))


def parse_diary_file(path: Path, slug: str) -> list[tuple[str, str, str]]:
    """Return [(date, time, body)] tuples for sections matching slug, in file order."""
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return []

    date_str = path.stem  # YYYY-MM-DD from filename
    entries: list[tuple[str, str, str]] = []
    current_time: str | None = None
    current_match: bool = False
    current_body: list[str] = []

    def flush():
        if current_match and current_time and current_body:
            body = "\n".join(current_body).strip()
            if body:
                entries.append((date_str, current_time, body))

    for line in text.splitlines():
        m = SECTION_RE.match(line)
        if m:
            flush()
            current_time = m.group(1)
            heading = m.group(2).strip()
            # Host follows the compact suffix in current capture output; accept
            # the reverse order too for entries written by earlier versions.
            heading = re.sub(r" @[^\s]+(?= \(before compact\)$|$)", "", heading)
            if heading.endswith(PRECOMPACT_SUFFIX):
                heading = heading[: -len(PRECOMPACT_SUFFIX)]
            current_match = heading == slug
            current_body = []
            continue
        if line.startswith("# "):
            # Day header — not part of any section
            continue
        if current_match:
            current_body.append(line)

    flush()
    return entries


def collect_entries(diary_dir: Path, slug: str, today: _dt.date,
                    lookback_days: int, max_entries: int) -> list[tuple[str, str, str]]:
    """Walk diary files from today backward, return newest entries first."""
    if not diary_dir.is_dir():
        return []

    collected: list[tuple[str, str, str]] = []
    for offset in range(lookback_days):
        day = today - _dt.timedelta(days=offset)
        path = diary_dir / f"{day.isoformat()}.md"
        if not path.is_file():
            continue
        # Remote entries can be appended after newer local entries. Reversing
        # first keeps the newest entry first when two share a minute.
        day_entries = sorted(reversed(parse_diary_file(path, slug)), key=lambda entry: entry[1], reverse=True)
        collected.extend(day_entries)
        if len(collected) >= max_entries:
            break

    return collected[:max_entries]


def format_message(slug: str, entries: list[tuple[str, str, str]]) -> str:
    lines = [f"Recent diary entries for `{slug}` (most recent first):"]
    for date_str, time_str, body in entries:
        lines.append(f"\n**{date_str} {time_str}**")
        lines.append(body)
    return "\n".join(lines)


def radar_context(cwd, deadline=None):
    if os.environ.get("SESSION_DIARY_LEDGER", "1") == "0":
        return ""
    try:
        import ledger
        import radar
        from contextlib import closing
        if not ledger.ledger_path().is_file():
            return ""
        import time
        import sqlite3
        deadline = time.monotonic() + 0.3 if deadline is None else deadline
        identity = radar.local_checkout(cwd)
        if identity is None:
            return ""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ""
        with closing(sqlite3.connect(ledger.ledger_path().resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=remaining)) as conn:
            conn.row_factory = sqlite3.Row
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
            items, checked = radar.cached_context_items(conn, identity, deadline)
        lines = radar.format_lines(items[:_env_int("SESSION_DIARY_RADAR_LIMIT", 5)])
        if lines:
            freshness = _dt.datetime.fromisoformat(checked.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M") if checked else "unknown"
            return f"Loose ends in this repo (ledger, checked {freshness}):\n" + "\n".join(lines)
    except Exception:
        pass
    return ""


def main(diary_dir: Path | None = None, today: _dt.date | None = None) -> int:
    try:
        event = json.load(sys.stdin)
        cwd = event.get("cwd", "") if isinstance(event, dict) else ""
    except Exception:
        emit(None)
        return 0

    slug = resolve_project_slug(cwd)
    if diary_dir is None:
        diary_dir = Path.home() / "diary"
    if today is None:
        today = _dt.date.today()

    try:
        entries = collect_entries(diary_dir, slug, today, LOOKBACK_DAYS, MAX_ENTRIES)
    except Exception:
        entries = []

    parts = [format_message(slug, entries)] if entries else []
    deadline = time.monotonic() + 0.3
    try:
        # A missing or broken guard_notes must not cost the diary and radar context.
        from guard_notes import session_context, log_shown
        notes = session_context(event, cwd, deadline)
    except Exception:
        notes = None
    context = radar_context(cwd, deadline)
    if context:
        parts.append(context)
    if notes:
        parts.append(notes)
    emit("\n\n".join(parts) or None)
    if notes:
        sys.stdout.flush()
        try:
            log_shown(event, notes, "SessionStart")
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
