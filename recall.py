#!/usr/bin/env python3
"""SessionStart recall: surfaces recent diary entries for the current project.

Reads the SessionStart hook event from stdin, resolves the project slug from
the working directory, scans the last 30 days of diary files at ~/diary/, and
emits the most recent K entries matching this project's slug as a
systemMessage.

The diary file is user-scoped (one file per day, all projects mixed). Recall
filters by slug so SessionStart context stays focused on the current repo.

Fails open: any error path emits no systemMessage and exits 0 — must never
block session start.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

LOOKBACK_DAYS = int(os.environ.get("SESSION_DIARY_LOOKBACK_DAYS", "30"))
MAX_ENTRIES = int(os.environ.get("SESSION_DIARY_RECALL_LIMIT", "5"))

# Matches a section header line: "## HH:MM — slug"
SECTION_RE = re.compile(r"^## (\d{2}:\d{2}) — (.+)$")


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
    out = {"continue": True, "suppressOutput": True}
    if message:
        out["systemMessage"] = message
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
            current_match = m.group(2).strip() == slug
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
        # parse_diary_file returns sections in file order (chronological within
        # the day). Reverse so newest-of-day comes first.
        day_entries = list(reversed(parse_diary_file(path, slug)))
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


def main(diary_dir: Path | None = None, today: _dt.date | None = None) -> int:
    try:
        event = json.load(sys.stdin)
        cwd = event.get("cwd", "")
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
        emit(None)
        return 0

    if not entries:
        emit(None)
        return 0

    emit(format_message(slug, entries))
    return 0


if __name__ == "__main__":
    sys.exit(main())
