"""Tests for recall.py — parsing, slug filtering, ordering, fail-open."""
import datetime as _dt
import io
import json
import sys
from pathlib import Path

import pytest


def test_late_appended_remote_entries_sorted_before_limit(tmp_path):
    import recall
    _write_diary(tmp_path, "2026-12-09", "# 2026-12-09\n"
                 "\n## 14:00 — project\n\nLocal work.\n"
                 "\n## 09:00 — project @example-host\n\nOlder remote work.\n"
                 "\n## 12:00 — project @example-host\n\nNoon remote work.\n")
    entries = recall.collect_entries(tmp_path, "project", _dt.date(2026, 12, 9), 1, 2)
    assert [entry[1] for entry in entries] == ["14:00", "12:00"]


def test_same_minute_entries_keep_newest_first(tmp_path):
    import recall
    _write_diary(tmp_path, "2026-12-09", "# 2026-12-09\n"
                 "\n## 14:00 — project (before compact)\n\nBefore compact.\n"
                 "\n## 14:00 — project\n\nSession end.\n")
    entries = recall.collect_entries(tmp_path, "project", _dt.date(2026, 12, 9), 1, 1)
    assert [entry[2].strip() for entry in entries] == ["Session end."]


def _write_diary(diary_dir: Path, date_str: str, content: str) -> Path:
    diary_dir.mkdir(parents=True, exist_ok=True)
    path = diary_dir / f"{date_str}.md"
    path.write_text(content, encoding="utf-8")
    return path


# --- parse_diary_file ---

def test_parse_filters_by_slug(tmp_path):
    import recall
    path = _write_diary(tmp_path, "2026-05-13", (
        "# 2026-05-13\n"
        "\n## 09:00 — project-a\n\nWorked on A.\n"
        "\n## 14:00 — project-b\n\nWorked on B.\n"
        "\n## 16:30 — project-a\n\nMore A.\n"
    ))
    entries = recall.parse_diary_file(path, "project-a")
    assert len(entries) == 2
    assert entries[0] == ("2026-05-13", "09:00", "Worked on A.")
    assert entries[1] == ("2026-05-13", "16:30", "More A.")


def test_parse_returns_empty_for_unknown_slug(tmp_path):
    import recall
    path = _write_diary(tmp_path, "2026-05-13",
        "# 2026-05-13\n\n## 09:00 — project-a\n\nWorked.\n")
    assert recall.parse_diary_file(path, "project-z") == []


def test_parse_handles_missing_file(tmp_path):
    import recall
    assert recall.parse_diary_file(tmp_path / "nope.md", "anything") == []


def test_parse_multiline_body(tmp_path):
    import recall
    path = _write_diary(tmp_path, "2026-05-13", (
        "# 2026-05-13\n"
        "\n## 09:00 — project-a\n\nLine one.\nLine two.\nLine three.\n"
    ))
    entries = recall.parse_diary_file(path, "project-a")
    assert len(entries) == 1
    assert entries[0][2] == "Line one.\nLine two.\nLine three."


# --- collect_entries ---

def test_collect_walks_days_in_reverse(tmp_path):
    import recall
    _write_diary(tmp_path, "2026-05-10",
        "# 2026-05-10\n\n## 10:00 — proj\n\nDay 10.\n")
    _write_diary(tmp_path, "2026-05-12",
        "# 2026-05-12\n\n## 10:00 — proj\n\nDay 12.\n")
    _write_diary(tmp_path, "2026-05-13",
        "# 2026-05-13\n\n## 10:00 — proj\n\nDay 13.\n")
    today = _dt.date(2026, 5, 13)
    entries = recall.collect_entries(tmp_path, "proj", today, lookback_days=30, max_entries=10)
    bodies = [e[2] for e in entries]
    assert bodies == ["Day 13.", "Day 12.", "Day 10."]


def test_collect_newest_within_day_first(tmp_path):
    import recall
    _write_diary(tmp_path, "2026-05-13", (
        "# 2026-05-13\n"
        "\n## 09:00 — proj\n\nMorning.\n"
        "\n## 18:00 — proj\n\nEvening.\n"
    ))
    today = _dt.date(2026, 5, 13)
    entries = recall.collect_entries(tmp_path, "proj", today, lookback_days=30, max_entries=10)
    bodies = [e[2] for e in entries]
    assert bodies == ["Evening.", "Morning."]


def test_collect_respects_max_entries(tmp_path):
    import recall
    for d in range(1, 8):
        _write_diary(tmp_path, f"2026-05-{d:02d}",
            f"# 2026-05-{d:02d}\n\n## 10:00 — proj\n\nDay {d}.\n")
    today = _dt.date(2026, 5, 7)
    entries = recall.collect_entries(tmp_path, "proj", today, lookback_days=30, max_entries=3)
    assert len(entries) == 3
    assert entries[0][2] == "Day 7."
    assert entries[2][2] == "Day 5."


def test_collect_respects_lookback_window(tmp_path):
    import recall
    _write_diary(tmp_path, "2026-04-01",
        "# 2026-04-01\n\n## 10:00 — proj\n\nOld.\n")
    _write_diary(tmp_path, "2026-05-13",
        "# 2026-05-13\n\n## 10:00 — proj\n\nRecent.\n")
    today = _dt.date(2026, 5, 13)
    # Window of 7 days excludes the April entry.
    entries = recall.collect_entries(tmp_path, "proj", today, lookback_days=7, max_entries=10)
    assert [e[2] for e in entries] == ["Recent."]


def test_collect_missing_diary_dir_returns_empty(tmp_path):
    import recall
    entries = recall.collect_entries(tmp_path / "nope", "proj", _dt.date(2026, 5, 13), 30, 10)
    assert entries == []


def test_collect_ignores_other_projects(tmp_path):
    import recall
    _write_diary(tmp_path, "2026-05-13", (
        "# 2026-05-13\n"
        "\n## 09:00 — other\n\nSomething else.\n"
        "\n## 18:00 — proj\n\nMine.\n"
    ))
    today = _dt.date(2026, 5, 13)
    entries = recall.collect_entries(tmp_path, "proj", today, lookback_days=30, max_entries=10)
    assert [e[2] for e in entries] == ["Mine."]


# --- main() emission ---

def test_main_emits_system_message(tmp_path, monkeypatch, capsys):
    import recall
    _write_diary(tmp_path, "2026-05-13",
        "# 2026-05-13\n\n## 10:00 — myrepo\n\nDid the thing.\n")

    # Stage a cwd whose directory name slugifies to "myrepo"
    repo_dir = tmp_path / "myrepo"
    repo_dir.mkdir()
    event = {"cwd": str(repo_dir)}
    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))

    rc = recall.main(diary_dir=tmp_path, today=_dt.date(2026, 5, 13))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["continue"] is True
    assert "additionalContext" in out["hookSpecificOutput"]
    assert "myrepo" in out["hookSpecificOutput"]["additionalContext"]
    assert "Did the thing." in out["hookSpecificOutput"]["additionalContext"]


def test_main_no_entries_emits_no_message(tmp_path, monkeypatch, capsys):
    import recall
    repo_dir = tmp_path / "myrepo"
    repo_dir.mkdir()
    event = {"cwd": str(repo_dir)}
    monkeypatch.setattr(sys, "stdin", _StringIOJson(event))

    rc = recall.main(diary_dir=tmp_path, today=_dt.date(2026, 5, 13))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert "hookSpecificOutput" not in out
    assert out["continue"] is True


def test_main_bad_stdin_exits_cleanly(monkeypatch, capsys, tmp_path):
    import recall
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json at all"))
    rc = recall.main(diary_dir=tmp_path, today=_dt.date(2026, 5, 13))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert "hookSpecificOutput" not in out


# --- helpers ---

class _StringIOJson:
    def __init__(self, obj):
        self._buf = io.StringIO(json.dumps(obj))
    def read(self, *a, **kw):
        return self._buf.read(*a, **kw)
    def readline(self, *a, **kw):
        return self._buf.readline(*a, **kw)
    def __iter__(self):
        return iter(self._buf)


def test_precompact_entries_belong_to_the_project(tmp_path):
    import datetime as _dt
    import recall
    today = _dt.date.today()
    (tmp_path / f"{today.isoformat()}.md").write_text(
        f"# {today}\n\n## 10:00 — proj (before compact)\n\nDid A.\n\n## 11:00 — proj\n\nDid B.\n"
        "\n## 12:00 — other (before compact)\n\nNot mine.\n", encoding="utf-8")
    entries = recall.collect_entries(tmp_path, "proj", today, 30, 5)
    assert [body for _, _, body in entries] == ["Did B.", "Did A."]


def test_bad_env_numbers_fall_back(monkeypatch):
    import recall
    monkeypatch.setenv("SESSION_DIARY_RECALL_LIMIT", "lots")
    assert recall._env_int("SESSION_DIARY_RECALL_LIMIT", 5) == 5
    monkeypatch.setenv("SESSION_DIARY_RECALL_LIMIT", "-3")
    assert recall._env_int("SESSION_DIARY_RECALL_LIMIT", 5) == 1


@pytest.mark.parametrize("heading", ["proj @example-host", "proj @example-host (before compact)",
                                   "proj (before compact) @example-host"])
def test_remote_heading_matches_slug(tmp_path, heading):
    import recall
    path = _write_diary(tmp_path, "2026-05-13", f"# 2026-05-13\n\n## 10:00 — {heading}\n\nRemote work.\n")
    assert recall.parse_diary_file(path, "proj") == [("2026-05-13", "10:00", "Remote work.")]
