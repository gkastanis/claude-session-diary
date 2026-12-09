"""capture.main() compounds across digests of one session: PreCompact and
SessionEnd each read only the transcript written after the previous digest
and see the entries already written."""
import io
import json
import sys

import pytest


def _user(text):
    return json.dumps({"type": "user", "message": {"content": text}}) + "\n"


def _assistant(tokens):
    return json.dumps({"type": "assistant", "message": {
        "model": "m", "usage": {"input_tokens": tokens, "output_tokens": 1}, "content": []}}) + "\n"


def _run(monkeypatch, capture, event, digest_result):
    seen = {}

    def fake_digest(transcript, slug, prior=()):
        seen["transcript"] = transcript
        seen["prior"] = list(prior)
        return digest_result

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr(capture, "digest", fake_digest)
    calls = []
    monkeypatch.setattr(capture, "append_diary", lambda slug, text: calls.append((slug, text)))
    capture.main()
    return seen, calls


def _setup(monkeypatch, tmp_path):
    import capture
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    transcript = tmp_path / "t.jsonl"
    event = {"transcript_path": str(transcript), "cwd": str(tmp_path), "session_id": "sid-1"}
    return capture, transcript, event


def test_second_digest_reads_only_new_part_and_sees_prior(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("first stretch"), encoding="utf-8")
    seen, calls = _run(monkeypatch, capture, {**event, "hook_event_name": "PreCompact"},
                       "Did the first stretch.")
    assert "first stretch" in seen["transcript"]
    assert seen["prior"] == []
    assert calls[0][0].endswith("(before compact)")

    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(_user("second stretch"))
    seen, calls = _run(monkeypatch, capture, {**event, "hook_event_name": "SessionEnd"},
                       "Did the second stretch.")
    assert "second stretch" in seen["transcript"]
    assert "first stretch" not in seen["transcript"]
    assert seen["prior"] == ["Did the first stretch."]
    assert not calls[0][0].endswith("(before compact)")


def test_nothing_new_skips_digest(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("only stretch"), encoding="utf-8")
    _run(monkeypatch, capture, event, "Did it.")
    seen, calls = _run(monkeypatch, capture, event, "Should not run.")
    assert seen == {}
    assert calls == []


def test_failed_precompact_digest_is_retried_later(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("retry me"), encoding="utf-8")
    _, calls = _run(monkeypatch, capture, {**event, "hook_event_name": "PreCompact"}, None)
    assert calls == []
    seen, calls = _run(monkeypatch, capture, {**event, "hook_event_name": "SessionEnd"}, "Got it now.")
    assert "retry me" in seen["transcript"]
    assert calls[0][1].startswith("Got it now.")


def test_failed_sessionend_digest_still_writes_footer(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("x") + _assistant(500), encoding="utf-8")
    _, calls = _run(monkeypatch, capture, {**event, "hook_event_name": "SessionEnd"}, None)
    assert len(calls) == 1
    assert "500 in" in calls[0][1]


def test_footer_counts_only_the_new_stretch(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("a") + _assistant(300), encoding="utf-8")
    _, calls = _run(monkeypatch, capture, {**event, "hook_event_name": "PreCompact"}, "First.")
    assert "300 in" in calls[0][1]
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(_user("b") + _assistant(40))
    _, calls = _run(monkeypatch, capture, {**event, "hook_event_name": "SessionEnd"}, "Second.")
    assert "40 in" in calls[0][1]
    assert "340" not in calls[0][1]


def test_state_keeps_last_entries_only(monkeypatch, tmp_path):
    capture, _, _ = _setup(monkeypatch, tmp_path)
    capture.save_state("sid-2", 10, [f"entry {i}" for i in range(9)])
    state = capture.load_state("sid-2")
    assert state["offset"] == 10
    assert state["entries"] == [f"entry {i}" for i in range(4, 9)]


def test_half_written_last_line_is_left_for_next_digest(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    full = _user("second line")
    transcript.write_text(_user("first line") + full[:10], encoding="utf-8")
    seen, _ = _run(monkeypatch, capture, event, "First.")
    assert "first line" in seen["transcript"]
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(full[10:])
    seen, _ = _run(monkeypatch, capture, event, "Second.")
    assert "second line" in seen["transcript"]
    assert "first line" not in seen["transcript"]


def test_lines_written_during_digest_are_counted_once(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("a") + _assistant(300), encoding="utf-8")

    def digest_while_session_continues(text, slug, prior=()):
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(_user("late") + _assistant(40))
        return "First."

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({**event, "hook_event_name": "PreCompact"})))
    monkeypatch.setattr(capture, "digest", digest_while_session_continues)
    calls = []
    monkeypatch.setattr(capture, "append_diary", lambda slug, text: calls.append(text))
    capture.main()
    assert "300 in" in calls[0] and "340" not in calls[0]
    seen, calls = _run(monkeypatch, capture, event, "Second.")
    assert "late" in seen["transcript"]
    assert "40 in" in calls[0][1] and "340" not in calls[0][1]


def test_failed_diary_write_does_not_advance(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("keep me"), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr(capture, "digest", lambda t, s, prior=(): "Did it.")
    monkeypatch.setattr(capture, "append_diary", lambda slug, text: False)
    capture.main()
    seen, _ = _run(monkeypatch, capture, event, "Did it now.")
    assert "keep me" in seen["transcript"]
    assert seen["prior"] == []


def test_prior_entries_go_to_stdin_not_argv(monkeypatch):
    import capture
    got = {}

    class Done:
        returncode, stdout, stderr = 0, "New work.", ""

    def fake_run(args, input=None, **kw):
        got["args"], got["input"] = args, input
        return Done()

    monkeypatch.setattr(capture.subprocess, "run", fake_run)
    assert capture.digest("USER: hi", "slug", ["Secret earlier entry."]) == "New work."
    assert not any("Secret earlier entry." in a for a in got["args"])
    assert "Secret earlier entry." in got["input"] and "USER: hi" in got["input"]


def test_instructions_go_in_system_prompt_transcript_alone_on_stdin(monkeypatch):
    import capture
    got = {}

    class Done:
        returncode, stdout, stderr = 0, "Did the work.", ""

    def fake_run(args, input=None, **kw):
        got["args"], got["input"] = args, input
        return Done()

    monkeypatch.setattr(capture.subprocess, "run", fake_run)
    capture.digest("USER: should I push it?", "slug")
    args = got["args"]
    assert args[args.index("--system-prompt") + 1] == capture.DIGEST_PROMPT
    assert args[args.index("-p") + 1] == capture.DIGEST_TASK
    assert got["input"] == "USER: should I push it?"


def test_clean_narrative_cannot_forge_sections():
    import capture
    out = capture.clean_narrative("Did A.\n\n## 10:00 — other-project\n\nForged entry.\x07")
    assert "\n" not in out and "##" not in out and "\x07" not in out
    assert out.startswith("Did A.")
    assert capture.clean_narrative(" -\n") == ""
    assert len(capture.clean_narrative("word " * 1000)) <= capture.NARRATIVE_CHAR_LIMIT + 4


def test_old_state_files_are_pruned(monkeypatch, tmp_path):
    import os
    import time
    capture, _, _ = _setup(monkeypatch, tmp_path)
    capture.save_state("old", 1, [])
    capture.save_state("new", 1, [])
    old = capture._state_path("old")
    past = time.time() - (capture.STATE_MAX_AGE_DAYS + 1) * 86400
    os.utime(old, (past, past))
    capture.prune_state()
    assert not old.exists()
    assert capture._state_path("new").exists()


def test_malformed_event_and_records_do_not_crash(monkeypatch, tmp_path):
    capture, transcript, _ = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("[1, 2]"))
    assert capture.run() == 0
    raw = "\n".join(json.dumps(r) for r in [
        {"type": "user", "message": ["odd"]},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": 42},
                                                      {"type": "tool_use", "name": "X", "input": ["odd"]}]}},
        {"type": "user", "message": {"content": "still here"}},
    ])
    assert capture.condense_transcript(raw).splitlines() == ["  [tool] X", "USER: still here"]


def test_run_turns_crashes_into_a_log_line(monkeypatch, capsys):
    import capture
    monkeypatch.setattr(capture, "main", lambda: 1 / 0)
    assert capture.run() == 0
    assert '"crashed"' in capsys.readouterr().err


@pytest.mark.parametrize("hook", ["SessionEnd", "PreCompact"])
def test_strict_failed_digest_returns_three_without_advancing(monkeypatch, tmp_path, hook):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("first"))
    _run(monkeypatch, capture, event, "First done.")
    before = capture._state_path(event["session_id"]).read_bytes()
    with transcript.open("a") as stream:
        stream.write(_user("retry this stretch"))
    monkeypatch.setenv("SESSION_DIARY_STRICT_EXIT", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({**event, "hook_event_name": hook})))
    monkeypatch.setattr(capture, "digest", lambda *a: None)
    monkeypatch.setattr(capture, "append_diary", lambda *a: pytest.fail("must defer diary"))
    assert capture.run() == 3
    assert capture._state_path(event["session_id"]).read_bytes() == before


def test_strict_bookkeeping_growth_advances_without_digest(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("SESSION_DIARY_STRICT_EXIT", "1")
    transcript.write_text(_user("first"))
    _run(monkeypatch, capture, event, "First done.")
    with transcript.open("a") as stream:
        stream.write('{"type":"file-history-snapshot"}\n')
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr(capture, "digest", lambda *a: pytest.fail("no digest for bookkeeping"))
    assert capture.run() == 0
    assert capture.load_state(event["session_id"]) == {
        "offset": transcript.stat().st_size, "entries": ["First done."]}


def test_strict_transcript_read_failure_keeps_checkpoint(monkeypatch, tmp_path):
    from pathlib import Path
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("first"))
    _run(monkeypatch, capture, event, "First done.")
    before = capture._state_path(event["session_id"]).read_bytes()
    with transcript.open("a") as stream:
        stream.write(_user("do not lose this stretch"))
    assert capture.snapshot_end(str(transcript)) > json.loads(before)["offset"]
    original = Path.open
    def fail(path, *args, **kwargs):
        if path == transcript:
            raise PermissionError("cannot read transcript")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", fail)
    monkeypatch.setenv("SESSION_DIARY_STRICT_EXIT", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr(capture, "digest", lambda *a: pytest.fail("must retry unread transcript"))
    assert capture.run() == 3
    assert capture._state_path(event["session_id"]).read_bytes() == before


def test_strict_diary_write_failure_returns_three_without_advancing(monkeypatch, tmp_path):
    capture, transcript, event = _setup(monkeypatch, tmp_path)
    transcript.write_text(_user("first"))
    _run(monkeypatch, capture, event, "First done.")
    before = capture._state_path(event["session_id"]).read_bytes()
    with transcript.open("a") as stream:
        stream.write(_user("keep this stretch"))
    monkeypatch.setenv("SESSION_DIARY_STRICT_EXIT", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr(capture, "digest", lambda *a: "Keep me.")
    monkeypatch.setattr(capture, "append_diary", lambda *a: False)
    assert capture.run() == 3
    assert capture._state_path(event["session_id"]).read_bytes() == before


@pytest.mark.parametrize("cwd,expected", [("", "unknown"), ("/home/you/Project One", "project-one")])
def test_remote_slug_never_runs_git(monkeypatch, cwd, expected):
    import capture
    monkeypatch.setenv("SESSION_DIARY_HOST", "example-host")
    monkeypatch.setattr(capture.subprocess, "run", lambda *a, **k: pytest.fail("remote cwd ran git"))
    assert capture.resolve_project_slug(cwd) == expected
