"""Ledger hook ordering, fail-open behavior, and optional recall context."""
import io
import json
import sys
from contextlib import closing

import pytest

import capture
import ledger
import recall
from test_extract import _pair, _write
from test_ledger import evidence, init_repo


def _capture(monkeypatch, tmp_path, narrative="work", hook="SessionEnd"):
    path = _write(tmp_path / "session.jsonl", _pair("git commit -m test", "[main abc1234] test", cwd=str(tmp_path)))
    event = {"transcript_path": str(path), "session_id": "sid", "cwd": str(tmp_path), "hook_event_name": hook}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    monkeypatch.setattr(capture, "digest", lambda *a: narrative)
    return path


def test_capture_ingests_after_real_diary_write(tmp_path, monkeypatch):
    import diary
    path = _capture(monkeypatch, tmp_path)
    diary_dir = tmp_path / "diary"
    monkeypatch.setattr(capture, "append_diary", lambda slug, text: diary.append_entry(slug, text, diary_dir))
    original = ledger.ingest
    def checked(conn, extracted, transcript_path, archive_path=None, *, remote=False):
        assert list(diary_dir.glob("*.md"))
        assert archive_path.is_file()
        original(conn, extracted, transcript_path, archive_path, remote=remote)
    monkeypatch.setattr(ledger, "ingest", checked)
    assert capture.main() == 0
    with closing(ledger.open_ledger()) as conn:
        assert ledger.counts(conn)["events"] == {"commit": 1}
        assert conn.execute("SELECT transcript_path FROM session").fetchone()[0] == str(path)


@pytest.mark.parametrize("narrative,hook", [("", "SessionEnd"), (None, "PreCompact")])
def test_capture_skipped_digest_still_ingests(tmp_path, monkeypatch, narrative, hook):
    _capture(monkeypatch, tmp_path, narrative, hook)
    monkeypatch.setattr(capture, "append_diary", lambda *a: True)
    assert capture.main() == 0
    with closing(ledger.open_ledger()) as conn:
        assert ledger.counts(conn)["events"] == {"commit": 1}


def test_capture_condensed_empty_still_ingests(tmp_path, monkeypatch):
    path = _capture(monkeypatch, tmp_path)
    path.write_text(json.dumps({"sessionId": "sid", "cwd": str(tmp_path), "type": "system"}) + "\n")
    monkeypatch.setattr(capture, "digest", lambda *a: pytest.fail("empty must not digest"))
    assert capture.main() == 0
    with closing(ledger.open_ledger()) as conn:
        assert ledger.counts(conn)["sessions"] == 1


def test_capture_ledger_failure_does_not_change_exit(tmp_path, monkeypatch, capsys):
    _capture(monkeypatch, tmp_path)
    monkeypatch.setattr(capture, "append_diary", lambda *a: True)
    def fail(*a, **kw):
        raise OSError("ledger unavailable")
    monkeypatch.setattr(ledger, "ingest", fail)
    assert capture.main() == 0
    assert "ledger_failed" in capsys.readouterr().err
    assert capture.load_state("sid")["offset"] > 0


def test_capture_ledger_disabled(tmp_path, monkeypatch):
    _capture(monkeypatch, tmp_path)
    monkeypatch.setattr(capture, "append_diary", lambda *a: True)
    monkeypatch.setenv("SESSION_DIARY_LEDGER", "0")
    assert capture.main() == 0
    assert not ledger.ledger_path().exists()
    assert not (tmp_path / "archive").exists()


def test_capture_ledger_reads_digest_snapshot(tmp_path, monkeypatch):
    path = _capture(monkeypatch, tmp_path)
    end = path.stat().st_size
    def digest(*a):
        with path.open("a") as fh:
            fh.write(json.dumps({"sessionId": "sid", "cwd": "/late", "timestamp": "2099"}) + "\n")
        return "work"
    monkeypatch.setattr(capture, "digest", digest)
    monkeypatch.setattr(capture, "append_diary", lambda *a: True)
    assert capture.main() == 0
    with closing(ledger.open_ledger()) as conn:
        assert conn.execute("SELECT cwd FROM session").fetchone()[0] == str(tmp_path)
    assert capture.load_state("sid")["offset"] == end


def test_recall_radar_without_diary_and_absent_ledger(tmp_path, monkeypatch, capsys):
    repo = init_repo(tmp_path / "repo")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": str(repo)})))
    assert recall.main(diary_dir=tmp_path / "diary") == 0
    assert "hookSpecificOutput" not in json.loads(capsys.readouterr().out)
    assert not ledger.ledger_path().exists()
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "fixture.jsonl")
    (repo / "new").write_text("untracked")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": str(repo)})))
    assert recall.main(diary_dir=tmp_path / "diary") == 0
    output = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert output.startswith("Loose ends in this repo (ledger, checked ")
    assert "1 untracked files" in output and "session fixture" in output


def test_recall_radar_limit_combined_and_fail_open(tmp_path, monkeypatch, capsys):
    import radar
    repo = init_repo(tmp_path / "repo")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "fixture.jsonl")
    import diary
    diary.append_entry("repo", "Diary text.", diary_dir=tmp_path)
    def fake(conn, checkout, deadline):
        assert checkout["worktree"] == str(repo)
        return [{"id": str(i), "repo_name": "repo", "branch": "main", "text": f"item{i}",
                 "last_ts": "", "session_id": "sid"} for i in range(8)], "2026-11-27T12:00:00Z"
    monkeypatch.setattr(radar, "cached_context_items", fake)
    monkeypatch.setenv("SESSION_DIARY_RADAR_LIMIT", "2")
    def run():
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": str(repo)})))
        assert recall.main(diary_dir=tmp_path) == 0
        return json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    output = run()
    assert "Diary text." in output and "item1" in output and "item2" not in output
    monkeypatch.setattr(radar, "cached_context_items", lambda *a, **kw: 1 / 0)
    assert "Diary text." in run()
    monkeypatch.setenv("SESSION_DIARY_LEDGER", "0")
    assert "Loose ends" not in run()


def test_r7_recall_identity_and_radar_share_deadline(tmp_path, monkeypatch):
    import radar
    import time
    repo = init_repo(tmp_path / "repo")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
    original = radar.local_checkout
    clock = [0.0]
    budgets = []
    def check(conn, checkout, deadline):
        budgets.append(deadline - time.monotonic())
        return [], ""
    # Capture git identity before replacing the clock shared with ledger.
    known = original(repo)
    def delayed_identity(cwd):
        budgets.append(0.3)
        clock[0] = 0.2
        return known
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(radar, "local_checkout", delayed_identity)
    monkeypatch.setattr(radar, "cached_context_items", check)
    assert recall.radar_context(str(repo)) == ""
    assert budgets[0] <= 0.3
    assert 0 < budgets[1] <= 0.101


def test_real_slow_status_obeys_total_budget(tmp_path, monkeypatch):
    import subprocess
    import time
    from types import SimpleNamespace
    repo = init_repo(tmp_path / "repo")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
    run = subprocess.run
    calls = []
    def slow(args, **kwargs):
        calls.append(kwargs["timeout"])
        # Actual subprocess, actual timeout, no git or home access.
        run([sys.executable, "-c", "import time; time.sleep(0.4)"],
            capture_output=True, text=True, timeout=kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout=str(repo / ".git") + "\n" + str(repo) + "\n")
    monkeypatch.setattr(ledger.subprocess, "run", slow)
    start = time.monotonic()
    assert recall.radar_context(str(repo)) == ""
    elapsed = time.monotonic() - start
    assert len(calls) == 1 and 0 < calls[0] <= 0.3
    assert elapsed < 0.45


def test_capture_refreshes_cache_for_session_and_event_repos(tmp_path):
    import radar
    session_repo = init_repo(tmp_path / "session-repo")
    event_repo = init_repo(tmp_path / "event-repo")
    (session_repo / "new").write_text("dirty")
    (event_repo / "new").write_text("dirty")
    records = _pair("git -C '" + str(event_repo) + "' commit -q -m test", "",
                    cwd=str(session_repo))
    path = _write(tmp_path / "sid.jsonl", records)
    capture.record_ledger(path, "sid", 0, path.stat().st_size)
    with closing(ledger.open_ledger()) as conn:
        keys = {row[0] for row in conn.execute("SELECT DISTINCT repo_key FROM radar_cache")}
        assert keys == {str(session_repo / ".git"), str(event_repo / ".git")}
        assert all(radar.cached_items(conn, key) for key in keys)


def test_capture_missing_transcript_skips_ledger(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "never-written.jsonl"
    capture.record_ledger(str(missing), "sid", 0, None)
    err = capsys.readouterr().err
    assert "ledger_skipped" in err and "no_transcript" in err
    assert "ledger_failed" not in err and "archive_failed" not in err
