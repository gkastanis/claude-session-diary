#!/usr/bin/env python3
"""Compute per-session metadata from a Claude Code transcript.

Parses the transcript JSONL (one record per line), sums token usage across all
assistant messages (once per message: Claude Code stores one response as
several records that repeat the same usage), counts tool_use blocks, derives session duration from the
first → last assistant timestamp, and picks the dominant model.

Output is shaped for the diary footer: a single italics line like

    _22m · 47.3K in / 8.2K out · 312K cache · 12 tools · claude-opus-4-7_

Returns empty dict / empty string on any parse failure — never raises.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import sys
from collections import Counter
from pathlib import Path


def _log(event: str, **fields) -> None:
    record = {"ts": _dt.datetime.now().isoformat(timespec="seconds"), "event": event}
    record.update(fields)
    sys.stderr.write(json.dumps(record) + "\n")
    sys.stderr.flush()


def _humanize_tokens(n: int) -> str:
    if n < 1_000:
        return str(n)
    if n < 1_000_000:
        s = f"{n / 1_000:.1f}K"
        return s.replace(".0K", "K")
    s = f"{n / 1_000_000:.1f}M"
    return s.replace(".0M", "M")


def _humanize_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "<1m"
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    rem = minutes % 60
    return f"{hours}h{rem}m" if rem else f"{hours}h"


def compute_metadata(transcript_path: str, start: int = 0, end: int | None = None) -> dict:
    """Aggregate stats across all assistant messages in a transcript.

    `start` and `end` are byte offsets: only records between them count, so a
    session digested in stretches gets one footer per stretch with no double
    counting.

    Returns an empty dict if the file is missing/unreadable or contains no
    assistant messages with usage data.
    """
    p = Path(transcript_path)
    if not p.is_file():
        return {}

    input_tokens = 0
    output_tokens = 0
    cache_read = 0
    cache_creation = 0
    tool_calls = 0
    # message id -> (usage, model) of its last record; records repeat these.
    by_id: dict[str, tuple[dict, str | None]] = {}
    pending: list[tuple[dict, str | None]] = []
    first_ts: str | None = None
    last_ts: str | None = None
    models: Counter = Counter()

    try:
        with p.open("rb") as fh:
            if 0 < start <= p.stat().st_size:
                fh.seek(start)
            pos = fh.tell()
            for raw_line in fh:
                pos += len(raw_line)
                if end is not None and pos > end:
                    break
                line = raw_line.decode("utf-8", errors="replace")
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("type") != "assistant":
                    continue

                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                model = _safe_model(msg.get("model"))
                msg_id = msg.get("id")
                if isinstance(msg_id, str) and msg_id:
                    by_id[msg_id] = (usage, model)
                else:
                    pending.append((usage, model))

                content = msg.get("content") or []
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            tool_calls += 1

                ts = rec.get("timestamp")
                if isinstance(ts, str) and ts:
                    if first_ts is None or ts < first_ts:
                        first_ts = ts
                    if last_ts is None or ts > last_ts:
                        last_ts = ts
    except Exception as e:
        _log("metadata_read_failed", err=str(e)[:300])
        return {}

    for usage, model in pending + list(by_id.values()):
        try:
            input_tokens += int(usage.get("input_tokens") or 0)
            output_tokens += int(usage.get("output_tokens") or 0)
            cache_read += int(usage.get("cache_read_input_tokens") or 0)
            cache_creation += int(usage.get("cache_creation_input_tokens") or 0)
        except (TypeError, ValueError):
            continue
        if model:
            models[model] += 1

    if input_tokens + output_tokens == 0 and not models:
        return {}

    duration_sec = 0.0
    if first_ts and last_ts and first_ts != last_ts:
        try:
            t1 = _dt.datetime.fromisoformat(first_ts.replace("Z", "+00:00"))
            t2 = _dt.datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
            duration_sec = max(0.0, (t2 - t1).total_seconds())
        except Exception:
            duration_sec = 0.0

    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read": cache_read,
        "cache_creation": cache_creation,
        "tool_calls": tool_calls,
        "duration_sec": duration_sec,
        "model": models.most_common(1)[0][0] if models else None,
    }


def _safe_model(model) -> str | None:
    return model if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9._:/@+-]{1,64}", model) else None


def format_footer(meta: dict) -> str:
    """Format metadata dict as a single italics line, or empty string."""
    if not meta:
        return ""
    parts: list[str] = []
    if meta.get("duration_sec"):
        parts.append(_humanize_duration(meta["duration_sec"]))
    in_tok = int(meta.get("input_tokens") or 0)
    out_tok = int(meta.get("output_tokens") or 0)
    if in_tok or out_tok:
        parts.append(f"{_humanize_tokens(in_tok)} in / {_humanize_tokens(out_tok)} out")
    if meta.get("cache_read"):
        parts.append(f"{_humanize_tokens(int(meta['cache_read']))} cache")
    if meta.get("tool_calls"):
        parts.append(f"{int(meta['tool_calls'])} tools")
    model = _safe_model(meta.get("model"))
    if model:
        parts.append(model)

    if not parts:
        return ""
    return f"_{' · '.join(parts)}_"
