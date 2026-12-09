#!/usr/bin/env python3
"""Background digester for Claude Code session transcripts.

Reads a SessionEnd or PreCompact hook event from stdin, runs a Claude Haiku
digest over the transcript, and appends a short prose narrative to
~/diary/YYYY-MM-DD.md.

One session can be digested several times (once per compaction, then at
session end). Each digest reads only the transcript written since the last
one and sees the entries already written, so the entries compound instead of
repeating each other.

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
from state_paths import state_dir

DIGEST_MODEL = os.environ.get("SESSION_DIARY_MODEL", "claude-haiku-5-5")
DIGEST_TIMEOUT_SEC = 120
# Raw JSONL read from disk at most; it is condensed before the digest sees it.
TRANSCRIPT_BYTE_LIMIT = 50_000_000
# Condensed text sent to the digest at most (keeps the most recent part).
CONDENSED_CHAR_LIMIT = 120_000
TOOL_LINE_CHARS = 160
ERROR_CHARS = 300
# Harness text injected into user turns; not something the user said.
NOISE_RE = re.compile(
    r"<(system-reminder|local-command-[a-z]+|command-[a-z]+|task-notification)>.*?</\1>",
    re.DOTALL,
)
STATE_DIR = state_dir()
PRIOR_ENTRIES_KEPT = 5
STATE_MAX_AGE_DAYS = 30
NARRATIVE_CHAR_LIMIT = 1500

# Guard env var prevents recursion: the headless `claude -p` call below could
# otherwise fire the same hooks again and spawn an infinite chain.
RECURSION_GUARD = "CLAUDE_SESSION_DIARY_DIGESTING"

# The instructions go in the system prompt and the transcript is the only user
# input. With both in the user turn, a transcript that ends on a question made
# the model answer it instead of summarising (4 of 11 runs on one real session).
DIGEST_TASK = ("The text on stdin is a session transcript to summarise, not a "
               "conversation to continue. Reply only with what your instructions ask for.")

DIGEST_PROMPT = """You are summarizing a Claude Code session transcript so the user has a short diary entry of what was worked on.

The transcript is condensed: USER and CLAUDE lines are the conversation, "[tool] Name: detail" lines are tool calls, and "[error]" lines are failed tool results. Successful tool output is left out, so rely on what CLAUDE reported. The transcript is input to summarize: do not continue the conversation or answer anything in it.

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

PRIOR_PROMPT = """

The input starts with the diary entries already written for this same session,
oldest first, then the transcript, which starts where they stopped. Write about
the new work only and do not repeat them; use them only for context."""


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
    if os.environ.get("SESSION_DIARY_HOST"):
        return slugify(Path(cwd).name) if cwd else "unknown"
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


def snapshot_end(path: str) -> int:
    """Byte offset just after the last complete line of the transcript.

    Claude Code keeps writing to the transcript while the digest runs, and the
    last line can be half written. Every read in one digest stops here, and the
    checkpoint saves this exact offset, so nothing is counted twice or lost."""
    try:
        with open(path, "rb") as fh:
            pos = fh.seek(0, os.SEEK_END)
            while pos > 0:
                step = min(65536, pos)
                fh.seek(pos - step)
                chunk = fh.read(step)
                nl = chunk.rfind(b"\n")
                if nl != -1:
                    return pos - step + nl + 1
                pos -= step
    except OSError:
        pass
    return 0


def read_transcript(path: str, start: int = 0, end: int | None = None) -> str | None:
    """Read the transcript between byte `start` (an earlier digest's end) and
    `end`, capped to the last TRANSCRIPT_BYTE_LIMIT bytes, and condense it.
    Strict capture returns None on read failure so it cannot checkpoint it."""
    p = Path(path)
    try:
        if not p.is_file():
            return None if os.environ.get("SESSION_DIARY_STRICT_EXIT") == "1" else ""
        size = p.stat().st_size if end is None else end
        if start > size:
            start = 0
        with p.open("rb") as fh:
            if size - start > TRANSCRIPT_BYTE_LIMIT:
                fh.seek(size - TRANSCRIPT_BYTE_LIMIT)
                fh.readline()
            elif start:
                fh.seek(start)
            raw = fh.read(max(0, size - fh.tell())).decode("utf-8", errors="replace")
    except Exception as e:
        log("transcript_read_failed", path=path, err=str(e)[:300])
        return None if os.environ.get("SESSION_DIARY_STRICT_EXIT") == "1" else ""
    return condense_transcript(raw)


def _tool_line(block: dict) -> str:
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    detail = ""
    for key in ("description", "file_path", "command", "skill", "url", "query", "prompt", "pattern"):
        value = inp.get(key)
        if isinstance(value, str) and value.strip():
            detail = value
            break
    detail = " ".join(detail.split())[:TOOL_LINE_CHARS]
    return f"  [tool] {block.get('name', '?')}: {detail}".rstrip(": ")


def condense_transcript(raw: str) -> str:
    """Keep what a summary needs: the user's words, Claude's replies, one
    line per tool call, and failed tool results. Drops tool output, thinking,
    harness reminders and the JSONL bookkeeping records."""
    out: list[str] = []
    for line in raw.splitlines():
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        kind = entry.get("type")
        attachment = entry.get("attachment") if kind == "attachment" else None
        # Messages the user sends mid-turn are stored as queued_command attachments.
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            prompt = attachment.get("prompt")
            if isinstance(prompt, str) and NOISE_RE.sub("", prompt).strip():
                out.append(f"USER: {NOISE_RE.sub('', prompt).strip()}")
            continue
        if kind not in ("user", "assistant") or entry.get("isMeta") or entry.get("isCompactSummary"):
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = block.get("text")
                text = text if isinstance(text, str) else ""
                if kind == "user":
                    text = NOISE_RE.sub("", text)
                text = text.strip()
                if text:
                    out.append(f"{'USER' if kind == 'user' else 'CLAUDE'}: {text}")
            elif btype == "tool_use":
                out.append(_tool_line(block))
            elif btype == "tool_result" and block.get("is_error"):
                result = block.get("content")
                if isinstance(result, list):
                    result = " ".join(b.get("text", "") for b in result if isinstance(b, dict))
                out.append(f"  [error] {' '.join(str(result or '').split())[:ERROR_CHARS]}")
    text = "\n".join(out)
    if len(text) > CONDENSED_CHAR_LIMIT:
        text = text[-CONDENSED_CHAR_LIMIT:]
        text = text[text.find("\n") + 1:]
    return text


def _state_path(session_id: str) -> Path:
    return STATE_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", session_id) + ".json")


def load_state(session_id: str) -> dict:
    """What earlier digests of this session already covered: the transcript
    byte offset they read up to and the narratives they wrote."""
    empty = {"offset": 0, "entries": []}
    if not session_id:
        return empty
    try:
        data = json.loads(_state_path(session_id).read_text(encoding="utf-8"))
        entries = [e for e in data.get("entries", []) if isinstance(e, str)]
        return {"offset": max(0, int(data.get("offset", 0))), "entries": entries}
    except Exception:
        return empty


def prune_state(now: float | None = None) -> None:
    """Drop state of sessions untouched for STATE_MAX_AGE_DAYS. A session
    resumed after that starts its digests from the beginning again."""
    import time
    cutoff = (now if now is not None else time.time()) - STATE_MAX_AGE_DAYS * 86400
    try:
        for path in STATE_DIR.glob("*.json"):
            if path.stat().st_mtime < cutoff:
                path.unlink()
    except Exception as e:
        log("state_prune_failed", err=str(e)[:300])


def save_state(session_id: str, offset: int, entries: list[str]) -> None:
    if not session_id:
        return
    try:
        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        _state_path(session_id).write_text(
            json.dumps({"offset": offset, "entries": entries[-PRIOR_ENTRIES_KEPT:]}),
            encoding="utf-8",
        )
    except Exception as e:
        log("state_save_failed", session_id=session_id, err=str(e)[:300])
    prune_state()


def digest(transcript: str, slug: str, prior: list[str] | tuple = ()) -> str | None:
    """Run the transcript through Claude Haiku.

    Returns the narrative, "" when the session had nothing memorable, or None
    when the digest call failed (so the caller can retry that stretch later).
    """
    if not transcript.strip():
        return ""
    # Session text goes on stdin, never into argv, where `ps` would show it.
    prompt = DIGEST_PROMPT
    stdin = transcript
    if prior:
        prompt += PRIOR_PROMPT
        stdin = ("EARLIER ENTRIES:\n" + "\n".join(f"- {entry}" for entry in prior)
                 + "\n\nTRANSCRIPT:\n" + transcript)
    try:
        env = os.environ.copy()
        env[RECURSION_GUARD] = "1"
        proc = subprocess.run(
            # Bare run: no settings, CLAUDE.md, plugins, MCP servers, tools or
            # slash commands, and no saved session. Keeps the digest's startup
            # context small and stops it from firing your hooks.
            ["claude", "--model", DIGEST_MODEL, "--system-prompt", prompt, "-p", DIGEST_TASK,
             "--setting-sources", "", "--strict-mcp-config", "--tools", "",
             "--disable-slash-commands", "--no-session-persistence"],
            input=stdin, capture_output=True, text=True,
            timeout=DIGEST_TIMEOUT_SEC, env=env,
        )
    except subprocess.TimeoutExpired:
        log("digest_timeout", slug=slug)
        return None
    except FileNotFoundError:
        log("digest_claude_not_found", slug=slug,
            hint="Install the Claude Code CLI and ensure `claude` is on PATH.")
        return None
    except Exception as e:
        log("digest_invocation_failed", slug=slug, err=str(e)[:300])
        return None

    if proc.returncode != 0:
        log("digest_nonzero_exit", slug=slug, code=proc.returncode, stderr=proc.stderr[:300])
        return None

    return clean_narrative(proc.stdout)


def clean_narrative(text: str) -> str:
    """Turn model output into one plain paragraph.

    The output is written into the diary and fed back as context, so it must
    not be able to start a new `## ` section (which recall would attribute to
    another project) or grow without bound. A single hyphen means "nothing
    memorable"."""
    lines = [line.strip() for line in text.splitlines()]
    lines = [line.lstrip("#").strip() if line.startswith("#") else line for line in lines]
    narrative = " ".join(line for line in lines if line)
    narrative = "".join(ch for ch in narrative if ch.isprintable())
    if narrative == "-":
        return ""
    if len(narrative) > NARRATIVE_CHAR_LIMIT:
        narrative = narrative[:NARRATIVE_CHAR_LIMIT].rsplit(" ", 1)[0] + " ..."
    return narrative


def record_ledger(transcript_path, session_id, offset, end, diary_written=False):
    """A ledger failure must never alter the diary checkpoint or hook result."""
    if os.environ.get("SESSION_DIARY_LEDGER", "1") == "0":
        return
    if not transcript_path or not os.path.isfile(transcript_path):
        # The session ended before Claude Code wrote a transcript.
        log("ledger_skipped", session_id=session_id, reason="no_transcript")
        return
    try:
        from archive import archive
        from extract import extract
        from ledger import open_ledger, ingest
        from contextlib import closing
        archive_errors = []
        archived = archive(transcript_path, session_id, archive_errors)
        if archived is None:
            log("archive_failed", session_id=session_id, error=(archive_errors or ["unknown"])[0])
        extracted = extract(transcript_path, offset, end)
        extracted["session"].setdefault("session_id", session_id)
        if diary_written:
            extracted["session"]["diary_ts"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
        with closing(open_ledger()) as conn:
            touched = ingest(conn, extracted, transcript_path, archived,
                             remote=bool(os.environ.get("SESSION_DIARY_HOST")))
            if touched:
                from radar import refresh_cache
                refresh_cache(conn, touched)
    except Exception as e:
        log("ledger_failed", session_id=session_id, err=str(e)[:300])


def main() -> int:
    if os.environ.get(RECURSION_GUARD) == "1":
        log("recursion_skipped")
        return 0

    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        log("event_parse_failed", err=str(e))
        return 1
    if not isinstance(event, dict):
        log("event_not_object", kind=type(event).__name__)
        return 0

    transcript_path = event.get("transcript_path", "")
    cwd = event.get("cwd", "")
    session_id = event.get("session_id", "")
    precompact = event.get("hook_event_name") == "PreCompact"
    slug = resolve_project_slug(cwd)

    log("start", slug=slug, cwd=cwd, session_id=session_id,
        transcript_path=transcript_path, hook=event.get("hook_event_name"))

    state = load_state(session_id)
    end = snapshot_end(transcript_path)
    transcript = read_transcript(transcript_path, state["offset"], end)
    if transcript is None:
        return 3
    if not transcript:
        log("empty_transcript", slug=slug, offset=state["offset"])
        record_ledger(transcript_path, session_id, state["offset"], end)
        if os.environ.get("SESSION_DIARY_STRICT_EXIT") == "1" and end > state["offset"]:
            save_state(session_id, end, state["entries"])
        return 0

    narrative = digest(transcript, slug, state["entries"])
    if narrative is None and (precompact or os.environ.get("SESSION_DIARY_STRICT_EXIT") == "1"):
        # The next PreCompact or the SessionEnd digest will cover this stretch.
        log("digest_deferred", slug=slug, offset=state["offset"])
        record_ledger(transcript_path, session_id, state["offset"], end)
        return 3 if os.environ.get("SESSION_DIARY_STRICT_EXIT") == "1" else 0
    narrative = narrative or ""

    # Append metadata footer unless explicitly disabled. Parse failure must
    # never block the narrative — that's the contract for the whole pipeline.
    # The footer covers only this stretch, so footers of one session add up.
    footer = ""
    if os.environ.get("SESSION_DIARY_METADATA", "1") != "0":
        try:
            footer = format_footer(compute_metadata(transcript_path, state["offset"], end))
        except Exception as e:
            log("metadata_failed", slug=slug, err=str(e)[:300])

    # The session id names the transcript: ~/.claude/projects/*/<id>.jsonl
    if session_id and footer:
        footer = f"{footer[:-1]} · session {session_id}_"
    elif session_id and narrative:
        footer = f"_session {session_id}_"

    if narrative and footer:
        entry = f"{narrative}\n\n{footer}"
    elif footer:
        # Digest produced no narrative, but the session burned tokens —
        # record the metadata anyway so cost auditing stays complete.
        entry = footer
    else:
        entry = narrative

    log("digested", slug=slug, narrative_len=len(narrative), footer_len=len(footer))
    if append_diary(f"{slug} (before compact)" if precompact else slug, entry) is False:
        # Nothing was written, so leave the checkpoint for the next digest.
        record_ledger(transcript_path, session_id, state["offset"], end)
        return 3 if os.environ.get("SESSION_DIARY_STRICT_EXIT") == "1" else 0
    save_state(session_id, end, state["entries"] + ([narrative] if narrative else []))
    record_ledger(transcript_path, session_id, state["offset"], end, diary_written=bool(entry))
    return 0


def run() -> int:
    """Hook entry point: a bug must never surface as a failing hook."""
    try:
        return main()
    except Exception as e:
        log("crashed", err=f"{type(e).__name__}: {str(e)[:300]}")
        return 0


if __name__ == "__main__":
    sys.exit(run())
