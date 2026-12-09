"""CLI subprocesses against fixture transcripts and temporary repos only."""
import gzip
import json
import subprocess
from pathlib import Path

from test_extract import _pair, _write
from test_ledger import init_repo

ROOT = Path(__file__).resolve().parent.parent


def run_cli(*args):
    return subprocess.run([str(ROOT / "diary"), *map(str, args)], text=True, capture_output=True, timeout=10)


def test_backfill_twice_live_preferred_archive_only_and_radar(tmp_path):
    repo = init_repo(tmp_path / "repo")
    project = tmp_path / "projects" / "project"
    project.mkdir(parents=True)
    records = _pair("git commit -m test", "[main abc1234] test", cwd=str(repo))
    _write(project / "sid.jsonl", records)
    subagents = project / "subagents"
    subagents.mkdir()
    (subagents / "skip.jsonl").write_text("{}\n")
    archives = tmp_path / "archives" / "project"
    archives.mkdir(parents=True)
    # A stale archived copy of the same session must lose to the live file.
    with gzip.open(archives / "sid.jsonl.gz", "wt") as fh:
        fh.write(json.dumps({"sessionId": "sid", "cwd": str(repo)}) + "\n")
    records2 = _pair("git switch -c feature", "", cwd=str(repo), sessionId="archive-only")
    with gzip.open(archives / "archive-only.jsonl.gz", "wt") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in records2))
    args = ("backfill", "--projects", project.parent, "--archive", archives.parent)
    first = run_cli(*args)
    assert first.returncode == 0, first.stderr
    counts = json.loads(first.stdout)
    assert counts == {"sessions": 2, "events": {"commit": 1, "branch_create": 1}, "repos": 1, "errors": 0}
    import ledger
    from contextlib import closing
    with closing(ledger.open_ledger()) as conn:
        assert conn.execute("SELECT count(*) FROM radar_cache").fetchone()[0] > 0
    second = run_cli(*args)
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout) == counts
    (repo / "untracked").write_text("dirty")
    view = run_cli("radar", "--repo", repo)
    assert view.returncode == 0, view.stderr
    assert "1 untracked files" in view.stdout
    assert "last: " in view.stdout and "session sid" in view.stdout
    line = next(line for line in view.stdout.splitlines() if "untracked files" in line)
    item_id = line.split()[0]
    hidden = run_cli("dismiss", item_id)
    assert hidden.returncode == 0, hidden.stderr
    assert "uncommitted" not in run_cli("radar", "--all").stdout
    assert run_cli("unknown").returncode == 2
    assert run_cli("dismiss").returncode == 2
    assert run_cli("dismiss", "unknown").returncode == 2


def test_backfill_counts_corrupt_archive_errors(tmp_path):
    projects = tmp_path / "empty-projects"
    archives = tmp_path / "archive" / "project"
    archives.mkdir(parents=True)
    (archives / "broken.jsonl.gz").write_bytes(b"not gzip")
    result = run_cli("backfill", "--projects", projects, "--archive", archives.parent)
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"sessions": 0, "events": {}, "repos": 0, "errors": 1}


def test_radar_age_filter_all_and_repo_combination(tmp_path):
    import datetime as dt
    from contextlib import closing
    import ledger
    from test_ledger import evidence
    repo = init_repo(tmp_path / "repo")
    (repo / "new").write_text("untracked")
    data = evidence(repo)
    stamp = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=40)).isoformat()
    data["session"]["first_ts"] = stamp
    data["session"]["last_ts"] = stamp
    for event in data["events"]:
        event["ts"] = stamp
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, data, "old.jsonl")
    result = run_cli("radar", "--repo", repo)
    assert result.returncode == 0
    assert "untracked files" not in result.stdout
    assert "more older than 30 days (diary radar --all)" in result.stdout
    # The live CLI refreshes even items hidden by the age filter.
    with closing(ledger.open_ledger()) as conn:
        assert conn.execute("SELECT count(*) FROM radar_cache").fetchone()[0] > 0
    for flags in [("--all",), ("--days", "60")]:
        result = run_cli("radar", "--repo", repo, *flags)
        assert result.returncode == 0
        assert "untracked files" in result.stdout
        assert "more older" not in result.stdout


def test_backfill_host_never_links_local_repo(tmp_path):
    # The remote cwd is a real local checkout: --host must still keep them apart.
    repo = init_repo(tmp_path / "repo")
    project = tmp_path / "mirror" / "project"
    project.mkdir(parents=True)
    _write(project / "remote-sid.jsonl", _pair("git commit -m test", "[main abc1234] test", cwd=str(repo)))
    archives = tmp_path / "archives"
    archives.mkdir()
    import os
    env_db = tmp_path / "ledger.db"
    result = subprocess.run([str(ROOT / "diary"), "backfill", "--projects", str(project.parent),
                             "--archive", str(archives), "--host", "example-host"],
                            text=True, capture_output=True, timeout=10,
                            env=dict(os.environ, SESSION_DIARY_LEDGER_DB=str(env_db)))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["repos"] == 0
