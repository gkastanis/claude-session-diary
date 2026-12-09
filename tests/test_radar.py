"""Radar checks against temporary git repositories and a local bare remote."""
import pytest
import shutil
import time
from contextlib import closing

import ledger
import radar
from test_ledger import evidence, git, init_repo


def setup_repo(tmp_path):
    repo = init_repo(tmp_path / "repo")
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "-b", "main")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-u", "origin", "main")
    git(repo, "remote", "set-head", "origin", "main")
    return repo


def commit(repo, text):
    (repo / "tracked").write_text(text)
    git(repo, "add", "tracked")
    git(repo, "commit", "-m", text)


def test_radar_all_kinds_dismiss_and_change(tmp_path):
    repo = setup_repo(tmp_path)
    commit(repo, "main ahead")
    git(repo, "switch", "-c", "feature")
    commit(repo, "feature work")
    (repo / "tracked").write_text("dirty")
    (repo / "new-file").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "main.jsonl")
        ledger.ingest(conn, evidence(repo, "feature", "branch_create", sid="feature-session"), "f.jsonl")
        ledger.ingest(conn, evidence(repo, "feature", sid="feature-session"), "f.jsonl")
        items = radar.loose_ends(conn)
        by_kind = {(i["kind"], i["branch"]): i for i in items}
        assert set(by_kind) == {("uncommitted", "feature"), ("unpushed", "main"),
                                ("unpushed", "feature"), ("not_merged", "feature")}
        assert by_kind["uncommitted", "feature"]["text"] == "uncommitted: 1 changed, 1 untracked"
        assert by_kind["unpushed", "main"]["text"] == "1 commit not pushed"
        item = by_kind["not_merged", "feature"]
        assert item["session_id"] == "f"
        assert len(item["id"]) == 8
        ledger.dismiss(conn, item["id"], item["fingerprint"])
        assert item["id"] not in {i["id"] for i in radar.loose_ends(conn)}
        commit(repo, "new feature commit")
        assert item["id"] in {i["id"] for i in radar.loose_ends(conn)}
        assert radar.loose_ends(conn, repo="unknown") == []
        git(repo, "switch", "main")
        git(repo, "merge", "feature")
        git(repo, "push", "origin", "main")
        assert not any(i["kind"] == "not_merged" for i in radar.loose_ends(conn))


def test_uncommitted_dismiss_changes_with_status(tmp_path):
    repo = init_repo(tmp_path / "repo")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "t.jsonl")
        (repo / "new").write_text("untracked")
        item = next(i for i in radar.loose_ends(conn) if i["kind"] == "uncommitted")
        ledger.dismiss(conn, item["id"], item["fingerprint"])
        assert not any(i["kind"] == "uncommitted" for i in radar.loose_ends(conn))
        (repo / "another").write_text("untracked")
        assert any(i["kind"] == "uncommitted" for i in radar.loose_ends(conn))


def test_budget_zero_gone_repo_and_failure(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "t.jsonl")
        def forbidden(*args, **kwargs):
            raise AssertionError("budget zero must start no subprocesses")
        monkeypatch.setattr(radar.subprocess, "run", forbidden)
        start = time.monotonic()
        assert radar.loose_ends(conn, budget_s=0) == []
        assert time.monotonic() - start < 0.1
        assert radar.loose_ends(conn) == []
        shutil.rmtree(repo)
        assert radar.loose_ends(conn) == []


def test_git_timeout_uses_remaining_budget(tmp_path, monkeypatch):
    calls = []
    def timeout(*args, **kwargs):
        calls.append(kwargs["timeout"])
        raise TimeoutError
    monkeypatch.setattr(radar.subprocess, "run", timeout)
    assert radar._git(tmp_path, ["status"], time.monotonic() + 0.05) is None
    assert 0 < calls[0] <= 0.05


def test_format_lines(tmp_path):
    items = [{"id": "abcdef12", "repo_name": "repo", "branch": "feature", "text": "2 commits not pushed",
              "last_ts": "2026-11-27T12:00:00Z", "session_id": "1234567890"}]
    lines = radar.format_lines(items)
    assert len(lines) == 1
    assert lines[0].startswith("abcdef12  repo  feature  2 commits not pushed")
    assert "last: 2026-11-27 " in lines[0] and lines[0].endswith("session 12345678")
    assert radar.format_lines([]) == []


def test_failed_git_evidence_does_not_report_branches(tmp_path):
    repo = init_repo(tmp_path / "repo")
    git(repo, "switch", "-c", "feature")
    commit(repo, "feature work")
    with closing(ledger.open_ledger()) as conn:
        for kind in ("branch_create", "commit"):
            data = evidence(repo, branch="feature", kind=kind)
            data["events"][0]["ok"] = False
            data["session"]["git_branch"] = ""
            ledger.ingest(conn, data, "fixture.jsonl")
        assert radar.loose_ends(conn) == []


def test_default_master_fallback_and_deleted_branch(tmp_path):
    repo = init_repo(tmp_path / "repo")
    git(repo, "branch", "-m", "master")
    git(repo, "switch", "-c", "feature")
    commit(repo, "feature work")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo, "feature", "branch_create"), "fixture.jsonl")
        assert any(i["kind"] == "not_merged" for i in radar.loose_ends(conn))
        git(repo, "switch", "master")
        git(repo, "branch", "-D", "feature")
        assert radar.loose_ends(conn) == []


def test_f1_only_touched_branches_and_f2_any_remote(tmp_path):
    repo = setup_repo(tmp_path)
    git(repo, "switch", "-c", "untouched")
    commit(repo, "unseen")
    git(repo, "branch", "--set-upstream-to=origin/main")
    git(repo, "switch", "-c", "issue", "main")
    commit(repo, "issue work")
    git(repo, "branch", "--set-upstream-to=origin/main")
    git(repo, "remote", "add", "issue-123", str(tmp_path / "remote.git"))
    git(repo, "push", "issue-123", "issue")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo, "issue"), "issue.jsonl")
        assert not any(i["kind"] == "unpushed" for i in radar.loose_ends(conn))
        commit(repo, "new local work")
        items = radar.loose_ends(conn)
        assert [(i["branch"], i["text"]) for i in items if i["kind"] == "unpushed"] == [
            ("issue", "1 commit not pushed")]
        git(repo, "branch", "--unset-upstream")
        assert any(i["kind"] == "unpushed" and i["branch"] == "issue" for i in radar.loose_ends(conn))


def test_r4_f3_multiple_observed_worktrees_and_removed_last(tmp_path):
    repo = setup_repo(tmp_path)
    other = tmp_path / "other"
    unseen = tmp_path / "unseen"
    git(repo, "worktree", "add", "-b", "feature", str(other))
    git(repo, "worktree", "add", "-b", "unseen", str(unseen))
    for path in (repo, other, unseen):
        (path / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "main.jsonl")
        nested = other / "nested"
        nested.mkdir()
        ledger.ingest(conn, evidence(nested, "feature"), "other.jsonl")
        dirty = [i for i in radar.loose_ends(conn) if i["kind"] == "uncommitted"]
        assert {i["worktree"] for i in dirty} == {str(repo), str(other)}
        assert str(other) in next(i["text"] for i in dirty if i["branch"] == "feature")
        git(repo, "worktree", "remove", "--force", str(other))
        dirty = [i for i in radar.loose_ends(conn) if i["kind"] == "uncommitted"]
        assert len(dirty) == 1 and dirty[0]["worktree"] == str(repo)


def test_r4_main_fallback_when_only_observed_worktree_removed(tmp_path):
    repo = setup_repo(tmp_path)
    other = tmp_path / "other"
    git(repo, "worktree", "add", "-b", "feature", str(other))
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(other, "feature"), "other.jsonl")
        git(repo, "worktree", "remove", str(other))
        (repo / "new").write_text("untracked")
        assert any(i["kind"] == "uncommitted" for i in radar.loose_ends(conn))


@pytest.mark.parametrize("reason", ["gone", "mr_merge", "patch_equivalent"])
def test_r5_squash_or_recorded_merge_suppresses_not_merged(tmp_path, reason):
    repo = setup_repo(tmp_path)
    git(repo, "switch", "-c", "feature")
    commit(repo, "feature work")
    if reason == "gone":
        git(repo, "push", "-u", "origin", "feature")
        git(repo, "push", "origin", "--delete", "feature")
    elif reason == "patch_equivalent":
        git(repo, "switch", "main")
        git(repo, "merge", "--squash", "feature")
        git(repo, "commit", "-m", "squashed")
        git(repo, "push", "origin", "main")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo, "feature", "branch_create"), "feature.jsonl")
        if reason == "mr_merge":
            ledger.ingest(conn, evidence(repo, "feature", "mr_merge"), "feature.jsonl")
        assert not any(i["kind"] == "not_merged" for i in radar.loose_ends(conn))


def test_r6_deadline_after_status_drops_item(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        clock = [0.0]
        original = radar._git
        def git_with_expiry(cwd, args, deadline):
            result = original(cwd, args, None)
            if "status" in args:
                clock[0] = 1.0
            return result if clock[0] < 1 else (result if "status" in args else None)
        monkeypatch.setattr(radar.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(radar, "_git", git_with_expiry)
        assert radar.loose_ends(conn, budget_s=0.3) == []


def test_r10_status_has_no_optional_locks_and_f5_detached(tmp_path, monkeypatch):
    repo = setup_repo(tmp_path)
    git(repo, "checkout", "--detach")
    (repo / "new").write_text("untracked")
    original = radar._git
    calls = []
    def observe(cwd, args, deadline):
        calls.append(args)
        return original(cwd, args, deadline)
    monkeypatch.setattr(radar, "_git", observe)
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        item = next(i for i in radar.loose_ends(conn) if i["kind"] == "uncommitted")
        assert item["branch"] == "(detached)"
        assert any(a[:2] == ["--no-optional-locks", "status"] for a in calls)


def test_f4_colliding_names_show_paths(tmp_path):
    common = {"repo_name": "same", "branch": "main", "kind": "unpushed",
              "id": "12345678", "text": "1 commit not pushed", "last_ts": "", "session_id": ""}
    items = [{**common, "repo_key": str(tmp_path / name / ".git"), "repo_path": str(tmp_path / name)}
             for name in ("first", "second")]
    lines = radar.format_lines(items)
    assert str(tmp_path / "first") in lines[0]
    assert str(tmp_path / "second") in lines[1]


def test_f6_skip_temp_common_dir(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        monkeypatch.setattr(radar, "_temp_root", lambda: tmp_path)
        assert radar.loose_ends(conn) == []


@pytest.mark.parametrize("changed,untracked,text", [
    (True, True, "uncommitted: 1 changed, 1 untracked"),
    (True, False, "uncommitted: 1 files"),
    (False, True, "1 untracked files"),
])
def test_f7_status_wording(tmp_path, changed, untracked, text):
    repo = setup_repo(tmp_path)
    if changed:
        (repo / "tracked").write_text("dirty")
    if untracked:
        (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        assert next(i for i in radar.loose_ends(conn) if i["kind"] == "uncommitted")["text"] == text


def test_r6_real_unborn_keeps_stable_status_item(tmp_path):
    repo = tmp_path / "unborn"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        data = evidence(repo)
        data["events"] = []
        ledger.ingest(conn, data, "s.jsonl")
        first = next(i for i in radar.loose_ends(conn) if i["kind"] == "uncommitted")
        assert first["branch"] == "main" and first["fingerprint"].startswith("unborn|")
        ledger.dismiss(conn, first["id"], first["fingerprint"])
        assert not any(i["kind"] == "uncommitted" for i in radar.loose_ends(conn))


def test_f4_home_paths_are_shortened():
    from pathlib import Path
    assert radar._short_path(Path.home() / "project") == "~/project"


def test_cached_recall_one_git_call_and_live_dismissal(tmp_path, monkeypatch):
    import recall
    repo = setup_repo(tmp_path)
    (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        items = radar.refresh_cache(conn)
        dirty = next(i for i in items if i["kind"] == "uncommitted")
        assert conn.execute("SELECT count(*) FROM radar_cache").fetchone()[0] == len(items)
        ledger.dismiss(conn, dirty["id"], dirty["fingerprint"])
    original = radar.subprocess.run
    calls = []
    def count(args, **kwargs):
        calls.append(args)
        return original(args, **kwargs)
    monkeypatch.setattr(radar.subprocess, "run", count)
    assert recall.radar_context(str(repo)) == ""
    assert len(calls) == 1 and "status" in calls[0] and "--no-optional-locks" in calls[0]
    (repo / "another").write_text("untracked")
    calls.clear()
    text = recall.radar_context(str(repo))
    assert "2 untracked files" in text and "checked 20" in text
    assert len(calls) == 1
    (repo / "new").unlink()
    (repo / "another").unlink()
    assert recall.radar_context(str(repo)) == ""


def test_cached_recall_other_worktrees_and_deterministic_limit(tmp_path, monkeypatch):
    import recall
    repo = setup_repo(tmp_path)
    other = tmp_path / "other"
    git(repo, "worktree", "add", "-b", "feature", str(other))
    (other / "new").write_text("untracked")
    commit(other, "feature work")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "main.jsonl")
        ledger.ingest(conn, evidence(other, "feature", "branch_create"), "feature.jsonl")
        expected = radar.refresh_cache(conn)
        assert expected == radar.ordered(expected)
    nested = repo / "nested"
    nested.mkdir()
    # Keep the current worktree clean, while retaining another worktree's item.
    nested.rmdir()
    monkeypatch.setenv("SESSION_DIARY_RADAR_LIMIT", "1")
    first = recall.radar_context(str(repo))
    assert len(first.splitlines()) == 2
    assert expected[0]["id"] in first
    assert all(recall.radar_context(str(repo)) == first for _ in range(3))
    checkout = radar.local_checkout(str(other))
    assert checkout["repo_key"] == str(repo / ".git")
    assert checkout["branch"] == "feature"
    assert checkout["head"] == git(other, "rev-parse", "HEAD")


def test_parallel_scan_uses_independent_workers_and_global_order(tmp_path, monkeypatch):
    import threading
    repos = [init_repo(tmp_path / str(i)) for i in range(8)]
    barrier = threading.Barrier(8)
    threads = set()
    def scan(known, state, budget_s=None):
        threads.add(threading.get_ident())
        barrier.wait(timeout=5)
        return [dict(kind="unpushed", branch="main", repo_key=known["repo_key"],
                     last_ts=f"2026-11-{int(known['repo_name']) + 1:02d}T00:00:00Z", worktree=None)], True
    with closing(ledger.open_ledger()) as conn:
        for repo in repos:
            ledger.ingest(conn, evidence(repo), repo.name + ".jsonl")
        monkeypatch.setattr(radar, "_scan_repo", scan)
        items = radar.loose_ends(conn)
    assert len(threads) == 8
    assert [i["last_ts"][8:10] for i in items] == [f"{i:02d}" for i in range(8, 0, -1)]


def test_cache_replacement_rollback_and_empty_refresh(tmp_path):
    repo = setup_repo(tmp_path)
    (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        items = radar.refresh_cache(conn)
        key = items[0]["repo_key"]
        conn.execute("""CREATE TEMP TRIGGER reject_cache BEFORE INSERT ON radar_cache
            BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
        import sqlite3
        with pytest.raises(sqlite3.IntegrityError):
            radar.store_cache(conn, [key], items)
        assert len(radar.cached_items(conn, key)) == len(items)
        conn.execute("DROP TRIGGER reject_cache")
        (repo / "new").unlink()
        assert radar.refresh_cache(conn) == []
        assert radar.cached_items(conn, key) == []


def test_order_uses_timestamp_instant_then_kind_then_branch():
    def item(stamp, kind="unpushed", branch="main"):
        return dict(last_ts=stamp, kind=kind, branch=branch)
    newest = item("2026-11-27T12:00:00.900Z")
    tied_a = item("2026-11-27T12:00:00Z", "uncommitted", "a")
    tied_b = item("2026-11-27T12:00:00.000Z", "uncommitted", "b")
    tied_kind = item("2026-11-27T12:00:00Z", "unpushed")
    oldest = item("2026-11-27T13:00:00+02:00")
    assert radar.ordered([oldest, tied_kind, tied_b, newest, tied_a]) == [
        newest, tied_a, tied_b, tied_kind, oldest]


@pytest.mark.parametrize("suppression", ["gone", "mr", "patch"])
def test_unpushed_suppresses_integrated_branch(tmp_path, suppression):
    repo = setup_repo(tmp_path)
    git(repo, "checkout", "-b", "feature")
    commit(repo, "feature")
    git(repo, "push", "-u", "origin", "feature")
    git(repo, "checkout", "main")
    git(repo, "merge", "--squash", "feature")
    git(repo, "commit", "-m", "squash")
    git(repo, "push", "origin", "main")
    git(repo, "push", "origin", "--delete", "feature")
    git(repo, "fetch", "--prune")
    if suppression != "gone":
        git(repo, "branch", "--unset-upstream", "feature")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo, branch="feature", kind="branch_create"), "s.jsonl")
        if suppression == "mr":
            # Make cherry report a new patch, so only merge evidence suppresses it.
            git(repo, "checkout", "feature")
            commit(repo, "another change")
            ledger.ingest(conn, evidence(repo, branch="feature", kind="mr_merge", sid="mr"), "mr.jsonl")
        assert not any(i["branch"] == "feature" and i["kind"] in ("unpushed", "not_merged")
                       for i in radar.loose_ends(conn))


@pytest.mark.parametrize("failure", ["git", "deadline", "slow_worktrees"])
def test_incomplete_scan_preserves_cache(tmp_path, monkeypatch, failure):
    repo = setup_repo(tmp_path)
    (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        items = radar.refresh_cache(conn)
        key = items[0]["repo_key"]
        before = [tuple(r) for r in conn.execute("SELECT * FROM radar_cache")]
        checked = conn.execute("SELECT radar_checked_at FROM repo").fetchone()[0]
        original = radar._git
        def failing(cwd, args, deadline):
            if failure == "git":
                return None
            if failure == "slow_worktrees" and "worktree" in args:
                time.sleep(0.03)
            return original(cwd, args, deadline)
        monkeypatch.setattr(radar, "_git", failing)
        if failure == "git":
            radar.refresh_cache(conn)
        else:
            partial, complete = radar.loose_ends(conn, budget_s=0 if failure == "deadline" else 0.01,
                                                with_completeness=True)
            radar.store_cache(conn, complete, partial)
        assert [tuple(r) for r in conn.execute("SELECT * FROM radar_cache")] == before
        assert conn.execute("SELECT radar_checked_at FROM repo").fetchone()[0] == checked


def test_older_refresh_cannot_replace_clean_newer_scan(tmp_path):
    repo = setup_repo(tmp_path)
    (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        items = radar.loose_ends(conn)
        key = items[0]["repo_key"]
        radar.store_cache(conn, [key], [], "2026-11-27T12:00:00+00:00")
        radar.store_cache(conn, [key], items, "2026-11-27T11:00:00+00:00")
        assert radar.cached_items(conn, key) == []
        checkout = radar.local_checkout(repo)
        _, checked = radar.cached_context_items(conn, checkout, time.monotonic() + 2)
        assert checked == "2026-11-27T12:00:00+00:00"


def test_unknown_checkout_skips_live_git(tmp_path, monkeypatch):
    repo = setup_repo(tmp_path)
    with closing(ledger.open_ledger()) as conn:
        def forbidden(*args):
            pytest.fail("unknown repo must not run git")
        monkeypatch.setattr(radar, "_git", forbidden)
        assert radar.cached_context_items(conn, radar.local_checkout(repo), time.monotonic() + 2) == ([], "")


def test_resolved_recorded_cwd_selects_worktree(tmp_path):
    repo = setup_repo(tmp_path)
    other = tmp_path / "other"
    git(repo, "worktree", "add", "-b", "feature", str(other))
    alias = tmp_path / "alias"
    alias.symlink_to(other, target_is_directory=True)
    (other / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(alias, branch="feature"), "s.jsonl")
        assert any(i["worktree"] == str(other) and i["kind"] == "uncommitted"
                   for i in radar.loose_ends(conn))


def test_refresh_timestamp_precedes_scan(tmp_path, monkeypatch):
    repo = setup_repo(tmp_path)
    (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        items = radar.loose_ends(conn)
        key = items[0]["repo_key"]
        def overlapping(*args, **kwargs):
            radar.store_cache(conn, [key], [])
            return items, {key}
        monkeypatch.setattr(radar, "loose_ends", overlapping)
        radar.refresh_cache(conn)
        assert radar.cached_items(conn, key) == []


@pytest.mark.parametrize("cached", [False, True])
def test_dismiss_current_unrecorded_worktree(tmp_path, monkeypatch, cached):
    import cli
    import recall
    repo = setup_repo(tmp_path)
    other = tmp_path / "other"
    git(repo, "worktree", "add", "-b", "feature", str(other))
    (other / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        checkout = radar.local_checkout(other)
        items, _ = radar.cached_context_items(conn, checkout, time.monotonic() + 2)
        item = next(i for i in items if i["worktree"] == str(other))
        if cached:
            radar.store_cache(conn, [item["repo_key"]], items)
            # Force the cache fallback rather than a successful live scan.
            monkeypatch.setattr(radar, "_git", lambda *args: None)
    monkeypatch.chdir(other)
    assert item["id"] in recall.radar_context(str(other))
    assert cli.main(["dismiss", item["id"]]) == 0
    assert item["id"] not in recall.radar_context(str(other))


def test_complete_clean_refresh_records_header_freshness(tmp_path):
    import recall
    repo = setup_repo(tmp_path)
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        assert radar.refresh_cache(conn) == []
        assert conn.execute("SELECT radar_checked_at FROM repo").fetchone()[0]
        assert radar.cached_items(conn, ledger.repo_key(repo)["repo_key"]) == []
    (repo / "new").write_text("untracked")
    context = recall.radar_context(str(repo))
    assert "checked " in context
    assert "checked unknown" not in context


def test_refresh_scans_only_selected_repos(tmp_path, monkeypatch):
    repos = [init_repo(tmp_path / str(i)) for i in range(2)]
    with closing(ledger.open_ledger()) as conn:
        for i, repo in enumerate(repos):
            ledger.ingest(conn, evidence(repo, sid=str(i)), str(i) + ".jsonl")
        key = ledger.repo_key(repos[0])["repo_key"]
        scanned = []
        original = radar._scan_repo
        def scan(known, state, budget_s=None):
            scanned.append(known["repo_key"])
            return original(known, state, budget_s)
        monkeypatch.setattr(radar, "_scan_repo", scan)
        radar.refresh_cache(conn, [key])
        assert scanned == [key]


def test_unavailable_repo_preserves_cache(tmp_path):
    repo = setup_repo(tmp_path)
    (repo / "new").write_text("untracked")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo), "s.jsonl")
        items = radar.refresh_cache(conn)
        key = items[0]["repo_key"]
        before = radar.cached_items(conn, key)
        repo.rename(tmp_path / "moved")
        radar.refresh_cache(conn)
        assert radar.cached_items(conn, key) == before


def setup_release_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2020-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-01T00:00:00Z")
    repo = setup_repo(tmp_path)
    git(repo, "remote", "set-head", "origin", "--delete")
    git(repo, "switch", "-c", "1.1.x")
    commit(repo, "release work beyond stale main")
    git(repo, "push", "-u", "origin", "1.1.x")
    return repo


def release_scan(repo, branch):
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo, branch, "branch_create"), "issue.jsonl")
        items, complete = radar.loose_ends(conn, with_completeness=True)
        assert complete
        return {i["kind"] for i in items if i["branch"] == branch}


@pytest.mark.parametrize("upstream", [False, True])
@pytest.mark.parametrize("keep_main", [False, True])
def test_release_base_cherry_pick_suppresses_integrated_branch(tmp_path, monkeypatch, upstream, keep_main):
    repo = setup_release_repo(tmp_path, monkeypatch)
    branch = "3594932-content-review-alpha4-context"
    git(repo, "switch", "-c", branch)
    if upstream:
        git(repo, "branch", "--set-upstream-to=origin/1.1.x")
    commit(repo, "issue change")
    git(repo, "switch", "1.1.x")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-02T00:00:00Z")
    git(repo, "cherry-pick", branch)
    git(repo, "push", "origin", "1.1.x")
    if not keep_main:
        git(repo, "branch", "-D", "main")
    assert git(repo, "cherry", "origin/1.1.x", branch).startswith("-")
    assert release_scan(repo, branch) == set()


@pytest.mark.parametrize("upstream", [False, True])
@pytest.mark.parametrize("equal_timestamp", [False, True])
def test_release_base_issue_squash_suppresses_integrated_branch(tmp_path, monkeypatch, upstream, equal_timestamp):
    repo = setup_release_repo(tmp_path, monkeypatch)
    branch = "3594944-page-set-versions"
    git(repo, "switch", "-c", branch)
    if upstream:
        git(repo, "branch", "--set-upstream-to=origin/1.1.x")
    commit(repo, "first issue change")
    commit(repo, "second issue change")
    git(repo, "switch", "1.1.x")
    if not equal_timestamp:
        monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-02T00:00:00Z")
    git(repo, "merge", "--squash", branch)
    git(repo, "commit", "-m", "fix: #3594944 Page set versions")
    git(repo, "push", "origin", "1.1.x")
    assert all(line.startswith("+") for line in git(repo, "cherry", "origin/1.1.x", branch).splitlines())
    assert release_scan(repo, branch) == set()


def test_release_base_issue_work_after_squash_still_reported(tmp_path, monkeypatch):
    repo = setup_release_repo(tmp_path, monkeypatch)
    branch = "3594944-page-set-versions"
    git(repo, "switch", "-c", branch)
    commit(repo, "first issue change")
    commit(repo, "second issue change")
    git(repo, "switch", "1.1.x")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-02T00:00:00Z")
    git(repo, "merge", "--squash", branch)
    git(repo, "commit", "-m", "fix: #3594944 Page set versions")
    git(repo, "push", "origin", "1.1.x")
    git(repo, "switch", branch)
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-03T00:00:00Z")
    commit(repo, "new issue work after merge")
    git(repo, "switch", "1.1.x")
    assert release_scan(repo, branch) == {"unpushed", "not_merged"}


def test_release_base_non_issue_unmerged_work_still_reported(tmp_path, monkeypatch):
    repo = setup_release_repo(tmp_path, monkeypatch)
    branch = "feature-work"
    git(repo, "switch", "-c", branch)
    commit(repo, "unmerged feature work")
    git(repo, "switch", "1.1.x")
    assert release_scan(repo, branch) == {"unpushed", "not_merged"}


@pytest.mark.parametrize("integration", ["ancestor", "cherry", "squash"])
def test_branch_own_remote_base_suppresses_integrated_branch(tmp_path, monkeypatch, integration):
    repo = setup_release_repo(tmp_path, monkeypatch)
    branch = "3594944-page-set-versions"
    git(repo, "switch", "-c", branch)
    git(repo, "branch", "--set-upstream-to=origin/1.1.x")
    commit(repo, "first issue change")
    if integration == "squash":
        commit(repo, "second issue change")
    git(repo, "switch", "1.1.x")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-02T00:00:00Z")
    if integration == "ancestor":
        git(repo, "merge", "--ff-only", branch)
    elif integration == "cherry":
        git(repo, "cherry-pick", branch)
    else:
        git(repo, "merge", "--squash", branch)
        git(repo, "commit", "-m", "fix: #3594944 Page set versions")
    git(repo, "push", "origin", "1.1.x")
    # The main checkout's upstream is origin/main; only the issue branch supplies the release base.
    git(repo, "switch", "main")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo, branch, "branch_create"), "issue.jsonl")
        items, complete = radar.loose_ends(conn, with_completeness=True)
        assert complete
        assert not any(i["branch"] == branch for i in items)


def test_pushed_branch_is_not_merged_into_its_own_upstream(tmp_path, monkeypatch):
    # Pushing a branch to origin/<same name> does not merge it into the release base.
    repo = setup_release_repo(tmp_path, monkeypatch)
    branch = "feature-pushed"
    git(repo, "switch", "-c", branch)
    commit(repo, "feature work")
    git(repo, "push", "-u", "origin", branch)
    git(repo, "switch", "1.1.x")
    assert release_scan(repo, branch) == {"not_merged"}


@pytest.mark.parametrize("origin_head", [True, False])
def test_feature_branch_checkout_still_reported(tmp_path, origin_head):
    # The main checkout sits on a pushed feature branch created in a session:
    # it is work, not the release line, with or without origin/HEAD.
    repo = setup_repo(tmp_path)
    if not origin_head:
        git(repo, "remote", "set-head", "origin", "--delete")
    git(repo, "switch", "-c", "v2")
    commit(repo, "v2 work")
    git(repo, "push", "-u", "origin", "v2")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo, "v2", "branch_create"), "v2.jsonl")
        items, complete = radar.loose_ends(conn, with_completeness=True)
    assert complete
    assert {i["kind"] for i in items if i["branch"] == "v2"} == {"not_merged"}



def kinds_after_scan(repo, branches):
    with closing(ledger.open_ledger()) as conn:
        for branch in branches:
            ledger.ingest(conn, evidence(repo, branch, "branch_create"), branch + ".jsonl")
        items, complete = radar.loose_ends(conn, with_completeness=True)
    assert complete
    return {b: {i["kind"] for i in items if i["branch"] == b} for b in branches}


def squash_on_main(repo, message):
    git(repo, "switch", "main")
    (repo / "tracked").write_text(message)
    git(repo, "add", "tracked")
    git(repo, "commit", "-m", message)
    git(repo, "push", "origin", "main")


def test_issue_squash_does_not_hide_sibling_branch(tmp_path):
    repo = setup_repo(tmp_path)
    for branch in ("3588982-part-a", "3588982-part-b"):
        git(repo, "switch", "-c", branch, "main")
        commit(repo, branch)
    squash_on_main(repo, "feat: #3588982 part a")
    assert kinds_after_scan(repo, ["3588982-part-b"])["3588982-part-b"] == {"unpushed", "not_merged"}


def test_issue_squash_does_not_hide_commits_beyond_pushed_copy(tmp_path):
    repo = setup_repo(tmp_path)
    git(repo, "switch", "-c", "3600002-fix")
    commit(repo, "pushed fix")
    git(repo, "push", "-u", "origin", "3600002-fix")
    commit(repo, "local follow-up")
    squash_on_main(repo, "fix: #3600002 Fix")
    assert kinds_after_scan(repo, ["3600002-fix"])["3600002-fix"] == {"unpushed", "not_merged"}


def test_issue_mention_in_commit_body_is_not_a_squash(tmp_path):
    repo = setup_repo(tmp_path)
    git(repo, "switch", "-c", "3600005-thing")
    commit(repo, "thing")
    git(repo, "switch", "main")
    (repo / "other").write_text("other")
    git(repo, "add", "other")
    git(repo, "commit", "-m", "task: #3600099 Other", "-m", "Follow-up to #3600005.")
    git(repo, "push", "origin", "main")
    assert kinds_after_scan(repo, ["3600005-thing"])["3600005-thing"] == {"unpushed", "not_merged"}


def test_pushed_copy_under_other_name_is_not_a_base(tmp_path):
    repo = setup_repo(tmp_path)
    git(repo, "switch", "-c", "local-work")
    commit(repo, "local work")
    git(repo, "push", "-u", "origin", "local-work:3600001-remote-name")
    git(repo, "switch", "main")
    assert kinds_after_scan(repo, ["local-work"])["local-work"] == {"not_merged"}


def test_feature_checkout_upstream_is_not_a_release_base(tmp_path):
    repo = setup_repo(tmp_path)
    git(repo, "remote", "set-head", "origin", "--delete")
    git(repo, "switch", "-c", "feature")
    commit(repo, "feature")
    git(repo, "push", "-u", "origin", "feature")
    git(repo, "switch", "-c", "sub")
    commit(repo, "sub")
    git(repo, "switch", "feature")
    git(repo, "merge", "--ff-only", "sub")
    git(repo, "push", "origin", "feature")
    assert kinds_after_scan(repo, ["sub"])["sub"] == {"not_merged"}


def test_feature_started_from_release_line_in_main_checkout_still_reported(tmp_path):
    # No origin/HEAD; the main checkout runs `git switch -c feat origin/main`, then pushes without -u.
    repo = setup_repo(tmp_path)
    git(repo, "remote", "set-head", "origin", "--delete")
    git(repo, "switch", "-c", "feat", "--track", "origin/main")
    commit(repo, "feature work")
    git(repo, "push", "origin", "feat")
    assert kinds_after_scan(repo, ["feat"])["feat"] == {"not_merged"}


def test_issue_squash_does_not_hide_commits_beyond_copy_pushed_without_upstream(tmp_path):
    repo = setup_repo(tmp_path)
    git(repo, "switch", "-c", "3600002-fix")
    commit(repo, "pushed fix")
    git(repo, "push", "origin", "3600002-fix")
    commit(repo, "local follow-up")
    squash_on_main(repo, "fix: #3600002 Fix")
    assert kinds_after_scan(repo, ["3600002-fix"])["3600002-fix"] == {"unpushed", "not_merged"}


def test_issue_squash_does_not_hide_branch_whose_pushed_copy_was_deleted(tmp_path):
    # Pushed without -u, follow-up committed locally, squash-merged, source branch deleted.
    repo = setup_repo(tmp_path)
    git(repo, "switch", "-c", "3600007-fix")
    commit(repo, "pushed fix")
    git(repo, "push", "origin", "3600007-fix")
    commit(repo, "local follow-up")
    squash_on_main(repo, "fix: #3600007 Fix")
    git(repo, "push", "origin", "--delete", "3600007-fix")
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(repo, "3600007-fix", "branch_create"), "create.jsonl")
        ledger.ingest(conn, evidence(repo, "3600007-fix", "push"), "push.jsonl")
        items, complete = radar.loose_ends(conn, with_completeness=True)
    assert complete
    assert {i["kind"] for i in items if i["branch"] == "3600007-fix"} == {"unpushed", "not_merged"}
