"""Tests for diary.append_entry — fail-open semantics, file shape, and the
capture.py wire-up that calls it after the digest."""
import datetime as _dt
import io
import json
import os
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
    monkeypatch.setattr(capture, "read_transcript", lambda p, start=0, end=None: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s, prior=(): "Did some work today.")

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    rc = capture.main()
    assert rc == 0
    assert len(diary_calls) == 1
    assert diary_calls[0][1] == "Did some work today.\n\n_session sid-test_"


def test_main_appends_metadata_footer(monkeypatch, tmp_path):
    """When SESSION_DIARY_METADATA is unset/1, capture appends the footer."""
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.delenv("SESSION_DIARY_METADATA", raising=False)
    monkeypatch.setattr(capture, "read_transcript", lambda p, start=0, end=None: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s, prior=(): "Did the thing.")
    monkeypatch.setattr(capture, "compute_metadata", lambda p, start=0, end=None: {"input_tokens": 100, "output_tokens": 50, "model": "claude-opus-4-7"})

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    capture.main()
    assert len(diary_calls) == 1
    body = diary_calls[0][1]
    assert body.startswith("Did the thing.")
    assert "_100 in / 50 out · claude-opus-4-7 · session sid_" in body


def test_main_metadata_only_when_digest_empty(monkeypatch, tmp_path):
    """If digest returns nothing but metadata is present, record the metadata anyway."""
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.delenv("SESSION_DIARY_METADATA", raising=False)
    monkeypatch.setattr(capture, "read_transcript", lambda p, start=0, end=None: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s, prior=(): "")
    monkeypatch.setattr(capture, "compute_metadata", lambda p, start=0, end=None: {"input_tokens": 100, "output_tokens": 50, "model": "x"})

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    capture.main()
    assert diary_calls[0][1] == "_100 in / 50 out · x · session sid_"


def test_main_disables_metadata_when_env_zero(monkeypatch, tmp_path):
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.setenv("SESSION_DIARY_METADATA", "0")
    monkeypatch.setattr(capture, "read_transcript", lambda p, start=0, end=None: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s, prior=(): "Did the thing.")
    # If compute_metadata is invoked despite the env disable, fail loudly.
    def boom(p, start=0, end=None):
        raise AssertionError("compute_metadata should not be called when SESSION_DIARY_METADATA=0")
    monkeypatch.setattr(capture, "compute_metadata", boom)

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    capture.main()
    assert diary_calls[0][1] == "Did the thing.\n\n_session sid_"


def test_main_metadata_failure_does_not_block_narrative(monkeypatch, tmp_path):
    """A broken metadata pass must not lose the digest narrative."""
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.delenv("SESSION_DIARY_METADATA", raising=False)
    monkeypatch.setattr(capture, "read_transcript", lambda p, start=0, end=None: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s, prior=(): "Important narrative.")
    def boom(p, start=0, end=None):
        raise RuntimeError("metadata blew up")
    monkeypatch.setattr(capture, "compute_metadata", boom)

    diary_calls = []
    monkeypatch.setattr(capture, "append_diary",
                        lambda slug, narrative: diary_calls.append((slug, narrative)))

    capture.main()
    assert diary_calls[0][1] == "Important narrative.\n\n_session sid_"


def test_main_calls_diary_even_with_empty_narrative(monkeypatch, tmp_path):
    """append_entry handles empty itself; capture should still call it (metadata off path)."""
    import capture

    transcript_path = tmp_path / "transcript.jsonl"
    transcript_path.write_text("dummy", encoding="utf-8")
    event = {"transcript_path": str(transcript_path), "cwd": str(tmp_path), "session_id": "sid"}

    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.setenv("SESSION_DIARY_METADATA", "0")
    monkeypatch.setattr(capture, "read_transcript", lambda p, start=0, end=None: "transcript text")
    monkeypatch.setattr(capture, "digest", lambda t, s, prior=(): "")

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


def test_parallel_appends_write_one_day_header(tmp_path):
    import subprocess
    import sys as _sys
    root = Path(__file__).resolve().parent.parent
    code = ("import sys, pathlib; sys.path.insert(0, sys.argv[1]); import diary; "
            "diary.append_entry('s' + sys.argv[3], 'Entry ' + sys.argv[3], diary_dir=pathlib.Path(sys.argv[2]))")
    procs = [subprocess.Popen([_sys.executable, "-c", code, str(root), str(tmp_path), str(i)],
                              stderr=subprocess.DEVNULL) for i in range(8)]
    assert all(p.wait() == 0 for p in procs)
    today = _dt.date.today().isoformat()
    body = (tmp_path / f"{today}.md").read_text(encoding="utf-8")
    assert body.count(f"# {today}\n") == 1
    assert body.count("\n## ") == 8


def test_append_entry_reports_failure(tmp_path, monkeypatch):
    import diary
    assert diary.append_entry("slug", "Text.", diary_dir=tmp_path) is True
    monkeypatch.setattr(Path, "mkdir", lambda self, *a, **kw: (_ for _ in ()).throw(OSError("x")))
    assert diary.append_entry("slug", "Text.", diary_dir=tmp_path / "blocked") is False


@pytest.mark.parametrize("stamp", ["2026-12-08T23:40:05.123Z", "2026-12-08T23:40:05.123+00:00"])
def test_entry_timestamp_uses_local_date_and_time(tmp_path, monkeypatch, stamp):
    import diary
    import time
    previous_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "Europe/Athens")
    time.tzset()
    monkeypatch.setenv("SESSION_DIARY_ENTRY_TS", stamp)
    monkeypatch.delenv("SESSION_DIARY_HOST", raising=False)
    local = _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone()
    try:
        assert local.hour == 1 and local.date() == _dt.date(2026, 12, 9)
        assert local.utcoffset() == _dt.timedelta(hours=2)
        assert diary.append_entry("project", "Remote work.", diary_dir=tmp_path)
        body = (tmp_path / f"{local.date().isoformat()}.md").read_text()
        assert body == (f"# {local.date().isoformat()}\n\n## {local:%H:%M} — project\n\nRemote work.\n")
    finally:
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        time.tzset()


@pytest.mark.parametrize("fraction", ["1", "12", "123", "123456", "123456789"])
@pytest.mark.parametrize("suffix", ["Z", "+00:00"])
def test_timestamp_fraction_normalized_for_python310(tmp_path, monkeypatch, fraction, suffix):
    import diary
    original = _dt.datetime
    class Python310Datetime(original):
        @classmethod
        def fromisoformat(cls, value):
            # Enforce the older parser contract even when tests run on newer Python.
            expected = "2026-12-08T23:40:05." + (fraction + "000000")[:6] + "+00:00"
            assert value == expected
            return original.fromisoformat(value)
    monkeypatch.setattr(diary._dt, "datetime", Python310Datetime)
    monkeypatch.setenv("SESSION_DIARY_ENTRY_TS", f"2026-12-08T23:40:05.{fraction}{suffix}")
    assert diary.append_entry("project", "Work.", diary_dir=tmp_path)


def test_append_cannot_forge_sections_or_controls(tmp_path, monkeypatch):
    import diary
    monkeypatch.delenv("SESSION_DIARY_ENTRY_TS", raising=False)
    monkeypatch.delenv("SESSION_DIARY_HOST", raising=False)
    narrative = ("Work.\x00\t\r\x7f\x85\n## 23:59 — other-project\n  ### Nested\n"
                 "# ## 23:59 — other-project\n# # # Spaced hashes\nEnd.\x07")
    assert diary.append_entry("project", narrative, diary_dir=tmp_path)
    body = next(tmp_path.glob("*.md")).read_text()
    assert body.count("\n## ") == 1
    assert "23:59 — other-project" in body
    assert not any(line.strip().startswith('#') for line in body.split('\n')[4:])
    assert all(c == '\n' or c.isprintable() for c in body)


def test_entry_host_suffix(tmp_path, monkeypatch):
    import diary
    monkeypatch.setenv("SESSION_DIARY_ENTRY_TS", "2026-12-08T21:40:05.123Z")
    monkeypatch.setenv("SESSION_DIARY_HOST", "example-host")
    assert diary.append_entry("project", "Remote work.", diary_dir=tmp_path)
    assert " — project @example-host\n" in next(tmp_path.glob("*.md")).read_text()


@pytest.mark.parametrize("host", ["", "   "])
def test_invalid_timestamp_falls_back_to_now(tmp_path, monkeypatch, host):
    import diary
    monkeypatch.setenv("SESSION_DIARY_ENTRY_TS", "invalid")
    monkeypatch.setenv("SESSION_DIARY_HOST", host)
    before = _dt.datetime.now()
    assert diary.append_entry("project", "Work.", diary_dir=tmp_path)
    after = _dt.datetime.now()
    bodies = [(p.name, p.read_text()) for p in tmp_path.glob("*.md")]
    assert len(bodies) == 1
    name, body = bodies[0]
    assert name in {f"{before:%Y-%m-%d}.md", f"{after:%Y-%m-%d}.md"}
    assert any(f"## {stamp:%H:%M} — project\n" in body for stamp in (before, after))
