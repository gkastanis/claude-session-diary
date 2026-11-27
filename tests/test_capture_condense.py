"""Verify capture.condense_transcript() keeps the conversation, one line per
tool call and failed results, and drops tool output, thinking and harness
noise."""
import json


def _jsonl(*entries):
    return "\n".join(json.dumps(e) for e in entries)


def test_keeps_conversation_tools_and_errors():
    import capture
    raw = _jsonl(
        {"type": "user", "message": {"content": "fix the bug<system-reminder>noise</system-reminder>"}},
        {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "secret reasoning"},
            {"type": "text", "text": "Looking now."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la", "description": "List files"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "huge output " * 100},
            {"type": "tool_result", "is_error": True, "content": [{"type": "text", "text": "Exit code 1 boom"}]},
        ]}},
        {"type": "attachment", "attachment": {"type": "queued_command", "prompt": "also check X"}},
        {"type": "api-request-blob", "message": {"content": "bookkeeping"}},
    )
    out = capture.condense_transcript(raw).splitlines()
    assert out == [
        "USER: fix the bug",
        "CLAUDE: Looking now.",
        "  [tool] Bash: List files",
        "  [error] Exit code 1 boom",
        "USER: also check X",
    ]


def test_skips_meta_and_reminder_only_turns():
    import capture
    raw = _jsonl(
        {"type": "user", "isMeta": True, "message": {"content": "meta"}},
        {"type": "user", "isCompactSummary": True, "message": {"content": "summary"}},
        {"type": "user", "message": {"content": "<task-notification>x</task-notification>"}},
        "not json",
    )
    assert capture.condense_transcript(raw) == ""


def test_keeps_most_recent_part_when_too_long(monkeypatch):
    import capture
    monkeypatch.setattr(capture, "CONDENSED_CHAR_LIMIT", 50)
    raw = _jsonl(*[{"type": "user", "message": {"content": f"message number {i}"}} for i in range(10)])
    out = capture.condense_transcript(raw)
    assert len(out) <= 50
    assert out.endswith("USER: message number 9")
    assert out.startswith("USER: ")
