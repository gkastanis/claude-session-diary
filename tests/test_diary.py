"""Tests for diary.append_entry — fail-open semantics, file shape, and the
capture.py wire-up that calls it after the digest."""
import datetime as _dt
import io
import json
import sys
from pathlib import Path

import pytest


# --- diary.append_entry behavior ---

def test_creates_file_with_header(tmp_path):
    import diary
    diary.append_entry("openbrain-drupal", "Worked on the dedup helper.", diary_dir=tmp_path)
    today = _dt.date.today().isoformat()
    path = tmp_path / f"{today}.md"
    assert path.exists()
    body = path.read_text(encoding="utf-8")
    assert body.startswith(f"# {today}\n")
    assert "## " in body
    assert "openbrain-drupal" in body
    assert "Worked on the dedup helper." in body


def test_appends_second_entry_without_duplicate_header(tmp_path):
    import diary
    diary.append_entry("slug-a", "First session narrative.", diary_dir=tmp_path)
    diary.append_entry("slug-b", "Second session narrative.", diary_dir=tmp_path)
    today = _dt.date.today().isoformat()
    body = (tmp_path / f"{today}.md").read_text(encoding="utf-8")
    assert body.count(f"# {today}\n") == 1
    assert "First session narrative." in body
    assert "Second session narrative." in body
    assert body.count("## ") == 2


def test_empty_narrative_is_noop(tmp_path):
    import diary
    diary.append_entry("slug", "", diary_dir=tmp_path)
    diary.append_entry("slug", "   \n\t  ", diary_dir=tmp_path)
    today = _dt.date.today().isoformat()
    assert not (tmp_path / f"{today}.md").exists()


def test_creates_diary_dir_if_missing(tmp_path):
    import diary
    nested = tmp_path / "nope" / "deeper"
    assert not nested.exists()
    diary.append_entry("slug", "Some narrative.", diary_dir=nested)
    today = _dt.date.today().isoformat()
    assert (nested / f"{today}.md").exists()


def test_failure_does_not_raise(tmp_path, monkeypatch, capsys):
    """If the filesystem fails, append_entry must swallow + log, not raise."""
    import diary
    def boom(self, *a, **kw):
        raise OSError("disk full simulation")
    monkeypatch.setattr(Path, "mkdir", boom)

    diary.append_entry("slug", "Anything.", diary_dir=tmp_path / "blocked")

    err = capsys.readouterr().err
    assert any("diary_failed" in line for line in err.splitlines())


def test_section_header_includes_timestamp_and_slug(tmp_path):
    import diary
    diary.append_entry("my-project", "Did things.", diary_dir=tmp_path)
    today = _dt.date.today().isoformat()
    body = (tmp_path / f"{today}.md").read_text(encoding="utf-8")
    section_lines = [l for l in body.splitlines() if l.startswith("## ")]
    assert len(section_lines) == 1
    line = section_lines[0]
    assert "my-project" in line
    assert " — " in line
    ts_part = line[3:].split(" — ")[0]
    assert len(ts_part) == 5 and ts_part[2] == ":"


# --- capture.py wire-up ---

def test_main_calls_diary_with_narrative(monkeypatch, tmp_path):
    """capture.main() should call append_diary with the narrative from digest()."""
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy transcript content", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid-test"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.setenv("SESSION_DIARY_METADATA", "0")
    monkeypatch.setattr(capture, "read_transcript", lambda p: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s: "Did some work today.")

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    rc = capture.main()
    assert rc == 0
    assert len(diary_calls) == 1
    assert diary_calls[0][1] == "Did some work today."


def test_main_appends_metadata_footer(monkeypatch, tmp_path):
    """When SESSION_DIARY_METADATA is unset/1, capture appends the footer."""
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.delenv("SESSION_DIARY_METADATA", raising=False)
    monkeypatch.setattr(capture, "read_transcript", lambda p: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s: "Did the thing.")
    monkeypatch.setattr(capture, "compute_metadata", lambda p: {"input_tokens": 100, "output_tokens": 50, "model": "claude-opus-4-7"})

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    capture.main()
    assert len(diary_calls) == 1
    body = diary_calls[0][1]
    assert body.startswith("Did the thing.")
    assert "_100 in / 50 out · claude-opus-4-7_" in body


def test_main_metadata_only_when_digest_empty(monkeypatch, tmp_path):
    """If digest returns nothing but metadata is present, record the metadata anyway."""
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.delenv("SESSION_DIARY_METADATA", raising=False)
    monkeypatch.setattr(capture, "read_transcript", lambda p: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s: "")
    monkeypatch.setattr(capture, "compute_metadata", lambda p: {"input_tokens": 100, "output_tokens": 50, "model": "x"})

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    capture.main()
    assert diary_calls[0][1] == "_100 in / 50 out · x_"


def test_main_disables_metadata_when_env_zero(monkeypatch, tmp_path):
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.setenv("SESSION_DIARY_METADATA", "0")
    monkeypatch.setattr(capture, "read_transcript", lambda p: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s: "Did the thing.")
    # If compute_metadata is invoked despite the env disable, fail loudly.
    def boom(p):
        raise AssertionError("compute_metadata should not be called when SESSION_DIARY_METADATA=0")
    monkeypatch.setattr(capture, "compute_metadata", boom)

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    capture.main()
    assert diary_calls[0][1] == "Did the thing."


def test_main_metadata_failure_does_not_block_narrative(monkeypatch, tmp_path):
    """A broken metadata pass must not lose the digest narrative."""
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.delenv("SESSION_DIARY_METADATA", raising=False)
    monkeypatch.setattr(capture, "read_transcript", lambda p: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s: "Important narrative.")
    def boom(p):
        raise RuntimeError("metadata blew up")
    monkeypatch.setattr(capture, "compute_metadata", boom)

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    capture.main()
    assert diary_calls[0][1] == "Important narrative."


def test_main_calls_diary_even_with_empty_narrative(monkeypatch, tmp_path):
    """append_entry handles empty itself; capture should still call it (metadata off path)."""
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.setenv("SESSION_DIARY_METADATA", "0")
    monkeypatch.setattr(capture, "read_transcript", lambda p: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s: "")

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    capture.main()
    assert len(diary_calls) == 1
    assert diary_calls[0][1] == ""


def test_recursion_guard_skips_digest(monkeypatch):
    """When RECURSION_GUARD is set, main() exits before reading stdin."""
    import capture
    monkeypatch.setenv(capture.RECURSION_GUARD, "1")
    # If main() tried to read stdin it would hang in tests; passing through
    # cleanly proves the guard short-circuited.
    rc = capture.main()
    assert rc == 0


# --- helpers ---

class _StringIOJson:
    """Minimal stdin replacement that yields one JSON event."""
    def __init__(self, obj):
        self._buf = io.StringIO(json.dumps(obj))
    def read(self, *a, **kw):
        return self._buf.read(*a, **kw)
    def readline(self, *a, **kw):
        return self._buf.readline(*a, **kw)
    def __iter__(self):
        return iter(self._buf)
