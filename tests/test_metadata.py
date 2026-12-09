"""Tests for metadata.py — transcript parsing, aggregation, formatting."""
import json
from pathlib import Path

import pytest


@pytest.mark.parametrize("model", ["ok\n## 23:59 — other-project", "bad\x00model",
                                   "bad model", "m" * 65, "ümlaut"])
def test_invalid_model_dropped_before_footer(tmp_path, model):
    import metadata
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [_asst_record(model=model, usage={"input_tokens": 1})])
    meta = metadata.compute_metadata(str(path))
    assert meta["model"] is None
    assert "\n" not in metadata.format_footer(meta)
    assert model not in metadata.format_footer(meta)
    assert model not in metadata.format_footer({"input_tokens": 1, "model": model})


def test_model_allowlist_preserved(tmp_path):
    import metadata
    model = "AZaz09._:/@+-" + "m" * 51
    path = tmp_path / "session.jsonl"
    _write_jsonl(path, [_asst_record(model=model, usage={"input_tokens": 1})])
    assert metadata.compute_metadata(str(path))["model"] == model


# --- compute_metadata ---

def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _asst_record(model="claude-opus-4-7", usage=None, tools=0, ts=None) -> dict:
    content = [{"type": "text", "text": "hi"}]
    for _ in range(tools):
        content.append({"type": "tool_use", "name": "Bash", "input": {}})
    return {
        "type": "assistant",
        "timestamp": ts or "2026-05-13T14:00:00.000Z",
        "message": {
            "model": model,
            "content": content,
            "usage": usage or {"input_tokens": 10, "output_tokens": 5,
                                "cache_read_input_tokens": 0,
                                "cache_creation_input_tokens": 0},
        },
    }


def test_missing_file_returns_empty(tmp_path):
    import metadata
    assert metadata.compute_metadata(str(tmp_path / "nope.jsonl")) == {}


def test_parses_single_assistant_message(tmp_path):
    import metadata
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [_asst_record(
        usage={"input_tokens": 100, "output_tokens": 50,
               "cache_read_input_tokens": 200, "cache_creation_input_tokens": 10},
        tools=2,
    )])
    meta = metadata.compute_metadata(str(p))
    assert meta["input_tokens"] == 100
    assert meta["output_tokens"] == 50
    assert meta["cache_read"] == 200
    assert meta["cache_creation"] == 10
    assert meta["tool_calls"] == 2
    assert meta["model"] == "claude-opus-4-7"


def test_sums_across_multiple_messages(tmp_path):
    import metadata
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [
        _asst_record(usage={"input_tokens": 10, "output_tokens": 5}, tools=1),
        _asst_record(usage={"input_tokens": 20, "output_tokens": 8}, tools=2),
        _asst_record(usage={"input_tokens": 30, "output_tokens": 12}, tools=0),
    ])
    meta = metadata.compute_metadata(str(p))
    assert meta["input_tokens"] == 60
    assert meta["output_tokens"] == 25
    assert meta["tool_calls"] == 3


def test_ignores_non_assistant_records(tmp_path):
    import metadata
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [
        {"type": "user", "message": {"content": "hi"}},
        _asst_record(usage={"input_tokens": 7, "output_tokens": 3}),
        {"type": "system", "message": "hello"},
    ])
    meta = metadata.compute_metadata(str(p))
    assert meta["input_tokens"] == 7
    assert meta["output_tokens"] == 3


def test_computes_duration_from_timestamps(tmp_path):
    import metadata
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [
        _asst_record(ts="2026-05-13T14:00:00.000Z"),
        _asst_record(ts="2026-05-13T14:22:30.000Z"),
    ])
    meta = metadata.compute_metadata(str(p))
    assert meta["duration_sec"] == pytest.approx(22 * 60 + 30, abs=1)


def test_dominant_model_wins(tmp_path):
    import metadata
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [
        _asst_record(model="claude-opus-4-7"),
        _asst_record(model="claude-opus-4-7"),
        _asst_record(model="claude-haiku-4-5"),
    ])
    assert metadata.compute_metadata(str(p))["model"] == "claude-opus-4-7"


def test_skips_malformed_lines(tmp_path):
    import metadata
    p = tmp_path / "t.jsonl"
    p.write_text(
        "not json at all\n"
        + json.dumps(_asst_record(usage={"input_tokens": 5, "output_tokens": 2})) + "\n"
        + "{ broken json\n",
        encoding="utf-8",
    )
    meta = metadata.compute_metadata(str(p))
    assert meta["input_tokens"] == 5


def test_empty_file_returns_empty(tmp_path):
    import metadata
    p = tmp_path / "empty.jsonl"
    p.write_text("", encoding="utf-8")
    assert metadata.compute_metadata(str(p)) == {}


def test_no_usage_returns_empty(tmp_path):
    import metadata
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [{"type": "user", "message": {"content": "hi"}}])
    assert metadata.compute_metadata(str(p)) == {}


# --- format_footer ---

def test_format_empty_meta_returns_empty_string():
    import metadata
    assert metadata.format_footer({}) == ""
    assert metadata.format_footer({"input_tokens": 0, "output_tokens": 0}) == ""


def test_format_full_meta():
    import metadata
    line = metadata.format_footer({
        "duration_sec": 22 * 60,
        "input_tokens": 47300,
        "output_tokens": 8200,
        "cache_read": 312000,
        "cache_creation": 5000,
        "tool_calls": 12,
        "model": "claude-opus-4-7",
    })
    assert line.startswith("_") and line.endswith("_")
    assert "22m" in line
    assert "47.3K in" in line
    assert "8.2K out" in line
    assert "312K cache" in line
    assert "12 tools" in line
    assert "claude-opus-4-7" in line


def test_format_omits_zero_fields():
    import metadata
    line = metadata.format_footer({
        "duration_sec": 0,
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read": 0,
        "tool_calls": 0,
        "model": None,
    })
    assert "cache" not in line
    assert "tools" not in line
    assert line == "_100 in / 50 out_"


def test_humanize_token_thresholds():
    import metadata
    assert metadata._humanize_tokens(0) == "0"
    assert metadata._humanize_tokens(999) == "999"
    assert metadata._humanize_tokens(1_000) == "1K"
    assert metadata._humanize_tokens(47_300) == "47.3K"
    assert metadata._humanize_tokens(1_000_000) == "1M"
    assert metadata._humanize_tokens(2_500_000) == "2.5M"


def test_humanize_duration_thresholds():
    import metadata
    assert metadata._humanize_duration(0) == "<1m"
    assert metadata._humanize_duration(30) == "<1m"
    assert metadata._humanize_duration(60) == "1m"
    assert metadata._humanize_duration(59 * 60) == "59m"
    assert metadata._humanize_duration(60 * 60) == "1h"
    assert metadata._humanize_duration(90 * 60) == "1h30m"


def test_one_response_split_over_records_counts_once(tmp_path):
    """Claude Code writes one response as several records (one per content
    block) that repeat the same message id and usage."""
    import metadata
    p = tmp_path / "t.jsonl"
    usage = {"input_tokens": 100, "output_tokens": 40}
    recs = []
    for i in range(3):
        r = _asst_record(usage=usage, tools=1)
        r["message"]["id"] = "msg_1"
        recs.append(r)
    other = _asst_record(usage={"input_tokens": 7, "output_tokens": 3}, model="claude-haiku-4-5")
    other["message"]["id"] = "msg_2"
    _write_jsonl(p, recs + [other])
    meta = metadata.compute_metadata(str(p))
    assert meta["input_tokens"] == 107
    assert meta["output_tokens"] == 43
    assert meta["tool_calls"] == 3
    assert meta["model"] == "claude-opus-4-7"


def test_odd_record_shapes_are_skipped(tmp_path):
    import metadata
    p = tmp_path / "t.jsonl"
    p.write_text("\n".join([
        json.dumps({"type": "assistant", "message": ["not", "a", "dict"]}),
        json.dumps({"type": "assistant", "message": {"usage": "nope"}}),
        json.dumps(_asst_record()),
    ]) + "\n", encoding="utf-8")
    assert metadata.compute_metadata(str(p))["input_tokens"] == 10
