"""Ledger merging, identity, permissions, and replay safety."""
import stat
import subprocess
from contextlib import closing

import ledger
import pytest


def git(path, *args):
    result = subprocess.run(["git", "-C", str(path), *args], text=True, capture_output=True, timeout=5)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def init_repo(path):
    path.mkdir()
    git(path, "init", "-b", "main")
    (path / "tracked").write_text("initial\n")
    git(path, "add", "tracked")
    git(path, "commit", "-m", "initial")
    return path


def evidence(path, branch="main", kind="commit", ts="2026-11-27T12:00:00Z", sid="session-id"):
    return {"session": {"session_id": sid, "cwd": str(path), "git_branch": branch,
                        "first_ts": ts, "last_ts": ts},
            "events": [{"ts": ts, "kind": kind, "cwd": str(path), "branch": branch,
                        "ref": branch, "detail": "git " + kind, "ok": True}]}


def test_ingest_merge_and_replay(tmp_path):
    repo = init_repo(tmp_path / "repo")
    path = tmp_path / "ledger.db"
    with closing(ledger.open_ledger(path)) as conn:
        data = evidence(repo)
        ledger.ingest(conn, data, "fixture.jsonl", "fixture.jsonl.gz")
        ledger.ingest(conn, data, "fixture.jsonl")
        assert ledger.counts(conn) == {"sessions": 1, "events": {"commit": 1}, "repos": 1}
        ledger.ingest(conn, evidence(repo, ts="2026-11-26T10:00:00Z"), "fixture.jsonl")
        ledger.ingest(conn, evidence(repo, ts="2026-11-28T10:00:00Z"), "fixture.jsonl")
        session = dict(conn.execute("SELECT * FROM session").fetchone())
        assert session["first_ts"] == "2026-11-26T10:00:00Z"
        assert session["last_ts"] == "2026-11-28T10:00:00Z"
        assert session["archive_path"] == "fixture.jsonl.gz"
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        for sidecar in path.parent.glob("ledger.db-*"):
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
        key = ledger.repo_key(str(repo))["repo_key"]
        assert ledger.last_session(conn, key, "main")["last_ts"] == session["last_ts"]
        assert ledger.last_session(conn, key, "missing")["session_id"] == "fixture"


def test_unknown_repo_stays_null_and_dismiss(tmp_path):
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(tmp_path / "gone"), "fixture.jsonl")
        assert conn.execute("SELECT repo_key FROM event").fetchone()[0] is None
        assert ledger.repos(conn) == []
        ledger.dismiss(conn, "abc12345", "sha")
        assert ledger.is_dismissed(conn, "abc12345", "sha")
        assert not ledger.is_dismissed(conn, "abc12345", "changed")


def test_remote_cwd_does_not_resolve_real_local_repo(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    assert ledger.repo_key(str(repo)) is not None
    data = evidence(repo)
    monkeypatch.setenv("SESSION_DIARY_HOST", "example-host")
    monkeypatch.setattr(ledger, "repo_key", lambda *a: pytest.fail("resolved remote cwd locally"))
    with closing(ledger.open_ledger()) as conn:
        assert ledger.ingest(conn, data, "remote-session.jsonl", remote=True) == set()
        assert conn.execute("SELECT repo_key FROM session").fetchone()[0] is None
        assert conn.execute("SELECT repo_key FROM event").fetchone()[0] is None
        assert ledger.repos(conn) == []


def test_worktrees_share_identity_and_repo_name(tmp_path):
    repo = init_repo(tmp_path / "main-worktree")
    git(repo, "remote", "add", "origin", "https://example.test/project.git")
    other = tmp_path / "other-worktree"
    git(repo, "worktree", "add", "-b", "feature", str(other))
    main = ledger.repo_key(str(repo))
    linked = ledger.repo_key(str(other))
    assert main["repo_key"] == linked["repo_key"]
    assert linked["repo_name"] == "main-worktree"
    assert main["repo_key"] == str(repo / ".git")
    assert main["origin_url"] == "https://example.test/project.git"
    assert ledger.repo_key(str(tmp_path / "gone")) is None
    assert ledger.repo_key(str(tmp_path)) is None


def test_file_edit_dedupe_across_ranges_and_event_repo_fallback(tmp_path):
    repo = init_repo(tmp_path / "repo")
    data = evidence(repo, kind="file_edit")
    # A session can visit several repos; event identity is resolved independently.
    data["session"]["cwd"] = str(tmp_path / "gone")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, data, "fixture.jsonl")
        data["events"][0]["ts"] = "2026-11-28T12:00:00Z"
        ledger.ingest(conn, data, "fixture.jsonl")
        assert ledger.counts(conn)["events"] == {"file_edit": 1}
        key = ledger.repo_key(str(repo))["repo_key"]
        assert ledger.last_session(conn, key)["session_id"] == "fixture"


def test_repo_identity_refreshes_origin(tmp_path):
    repo = init_repo(tmp_path / "repo")
    first = ledger.repo_key(str(repo))
    git(repo, "remote", "add", "origin", "https://example.test/new.git")
    second = ledger.repo_key(str(repo))
    assert first["repo_key"] == second["repo_key"]
    assert second["origin_url"] == "https://example.test/new.git"


def test_r3_origin_changes_do_not_split_repo(tmp_path):
    repo = init_repo(tmp_path / "repo")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "a.jsonl")
        git(repo, "remote", "add", "origin", "https://example.test/first.git")
        ledger.ingest(conn, evidence(repo), "b.jsonl")
        git(repo, "remote", "set-url", "origin", "https://example.test/second.git")
        ledger.ingest(conn, evidence(repo), "c.jsonl")
        assert len(ledger.repos(conn)) == 1
        assert ledger.repos(conn)[0]["origin_url"] == "https://example.test/second.git"
        assert ledger.repos(conn)[0]["common_dir"] == str(repo / ".git")


def test_resolve_events_before_write_transaction(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    with closing(ledger.open_ledger()) as conn:
        original = ledger.repo_key
        observed = []
        def checked(cwd, **kwargs):
            observed.append(conn.in_transaction)
            assert not conn.in_transaction
            return original(cwd, **kwargs)
        monkeypatch.setattr(ledger, "repo_key", checked)
        ledger.ingest(conn, evidence(repo), "a.jsonl")
        assert observed == [False, False]


def test_transcript_filename_controls_ingest_id(tmp_path):
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(tmp_path, sid="foreign"), "own-id.jsonl.gz")
        assert conn.execute("SELECT session_id FROM session").fetchone()[0] == "own-id"
        assert conn.execute("SELECT session_id FROM event").fetchone()[0] == "own-id"


def test_r3_migrate_old_origin_keys_and_dismissals(tmp_path):
    import hashlib
    import sqlite3
    repo = init_repo(tmp_path / "repo")
    path = tmp_path / "old.db"
    common = str(repo / ".git")
    old = common + "|https://example.test/r.git"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE repo (repo_key TEXT PRIMARY KEY, repo_name TEXT, toplevel TEXT, last_seen TEXT)")
        conn.execute("INSERT INTO repo VALUES (?, ?, ?, ?)", (old, "repo", str(repo), "2026-11-27"))
    with closing(ledger.open_ledger(path)) as conn:
        # Simulate a dismissal still carrying an old origin-based identity.
        old_id = hashlib.sha1(f"{old}|unpushed|main".encode()).hexdigest()[:8]
        ledger.dismiss(conn, old_id, "sha", repo_key=old, kind="unpushed", ref="main")
        conn.execute("UPDATE repo SET repo_key=?, common_dir=NULL WHERE repo_key=?", (old, common))
        conn.commit()
    with closing(ledger.open_ledger(path)) as conn:
        row = ledger.repos(conn)[0]
        assert row["repo_key"] == common and row["origin_url"] == "https://example.test/r.git"
        new_id = hashlib.sha1(f"{common}|unpushed|main".encode()).hexdigest()[:8]
        assert ledger.is_dismissed(conn, new_id, "sha")
