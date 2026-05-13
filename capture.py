#!/usr/bin/env python3
"""Background digester for Claude Code session transcripts.

Reads the SessionEnd hook event from stdin, runs a Claude Haiku digest over
the transcript, and appends a short prose narrative to ~/diary/YYYY-MM-DD.md.

Logs every step (start, digested, diary_appended, failed) as JSONL to stderr,
which capture.sh redirects to a log file.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from diary import append_entry as append_diary
from metadata import compute_metadata, format_footer

DIGEST_MODEL = os.environ.get("SESSION_DIARY_MODEL", "claude-haiku-4-5-20251001")
TRANSCRIPT_BYTE_LIMIT = 200_000
DIGEST_TIMEOUT_SEC = 120

# Guard env var prevents recursion: the headless `claude -p` call below also
# fires SessionEnd hooks, which would otherwise spawn an infinite chain.
RECURSION_GUARD = "CLAUDE_SESSION_DIARY_DIGESTING"

DIGEST_PROMPT = """You are summarizing a Claude Code session transcript so the user has a short diary entry of what was worked on.

Output ONLY a 1-3 sentence narrative of what was actually worked on this session, in past tense, plain prose. No prefix, no quotes, no markdown.

If the session contained nothing memorable (just exploration, no concrete work), output a single hyphen `-`.

GOOD examples:
- "Shipped the dedup helper and wired it into the SessionEnd capture path. Calibrated the cosine threshold to 0.78 against a 10-pair test set."
- "Debugged a 401 cascade in the backfill writer — turned out OAuth tokens expire at 60min and we were holding one for the whole run."
- "Drafted the README for the diary repo and ran tests; everything green."

BAD examples (do not produce these):
- Listing tool calls or file paths verbatim
- Re-explaining what a function does
- Multi-paragraph essays

Output ONLY the narrative sentence(s) or a single hyphen — no preamble, no JSON."""


def log(event: str, **fields) -> None:
    record = {"ts": _dt.datetime.now().isoformat(timespec="seconds"), "event": event}
    record.update(fields)
    sys.stderr.write(json.dumps(record) + "\n")
    sys.stderr.flush()


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "unknown"


def resolve_project_slug(cwd: str) -> str:
    cwd_path = Path(cwd) if cwd else Path.cwd()
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd_path), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode == 0:
            return slugify(Path(result.stdout.strip()).name)
    except Exception:
        pass
    return slugify(cwd_path.name)


def read_transcript(path: str) -> str:
    p = Path(path)
    if not p.is_file():
        return ""
    try:
        size = p.stat().st_size
        with p.open("rb") as fh:
            if size > TRANSCRIPT_BYTE_LIMIT:
                fh.seek(size - TRANSCRIPT_BYTE_LIMIT)
                fh.readline()
            return fh.read().decode("utf-8", errors="replace")
    except Exception as e:
        log("transcript_read_failed", path=path, err=str(e)[:300])
        return ""


def digest(transcript: str, slug: str) -> str:
    """Run the transcript through Claude Haiku; return narrative string."""
    if not transcript.strip():
        return ""
    try:
        env = os.environ.copy()
        env[RECURSION_GUARD] = "1"
        proc = subprocess.run(
            ["claude", "--model", DIGEST_MODEL, "-p", DIGEST_PROMPT],
            input=transcript, capture_output=True, text=True,
            timeout=DIGEST_TIMEOUT_SEC, env=env,
        )
    except subprocess.TimeoutExpired:
        log("digest_timeout", slug=slug)
        return ""
    except FileNotFoundError:
        log("digest_claude_not_found", slug=slug,
            hint="Install the Claude Code CLI and ensure `claude` is on PATH.")
        return ""
    except Exception as e:
        log("digest_invocation_failed", slug=slug, err=str(e)[:300])
        return ""

    if proc.returncode != 0:
        log("digest_nonzero_exit", slug=slug, code=proc.returncode, stderr=proc.stderr[:300])
        return ""

    narrative = proc.stdout.strip()
    # A single hyphen signals "nothing memorable" — treat as empty.
    if narrative == "-":
        return ""
    return narrative


def main() -> int:
    if os.environ.get(RECURSION_GUARD) == "1":
        log("recursion_skipped")
        return 0

    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        log("event_parse_failed", err=str(e))
        return 1

    transcript_path = event.get("transcript_path", "")
    cwd = event.get("cwd", "")
    session_id = event.get("session_id", "")
    slug = resolve_project_slug(cwd)

    log("start", slug=slug, cwd=cwd, session_id=session_id, transcript_path=transcript_path)

    transcript = read_transcript(transcript_path)
    if not transcript:
        log("empty_transcript", slug=slug)
        return 0

    narrative = digest(transcript, slug)

    # Append metadata footer unless explicitly disabled. Parse failure must
    # never block the narrative — that's the contract for the whole pipeline.
    footer = ""
    if os.environ.get("SESSION_DIARY_METADATA", "1") != "0":
        try:
            footer = format_footer(compute_metadata(transcript_path))
        except Exception as e:
            log("metadata_failed", slug=slug, err=str(e)[:300])

    if narrative and footer:
        entry = f"{narrative}\n\n{footer}"
    elif footer:
        # Digest produced no narrative, but the session burned tokens —
        # record the metadata anyway so cost auditing stays complete.
        entry = footer
    else:
        entry = narrative

    log("digested", slug=slug, narrative_len=len(narrative), footer_len=len(footer))
    append_diary(slug, entry)
    return 0


if __name__ == "__main__":
    sys.exit(main())
