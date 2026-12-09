"""Remote pulls use only temporary mirrors, fake rsync, and a tiny capture script."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import cli
import capture
import remote


@pytest.fixture
def setup_pull(tmp_path, monkeypatch):
    monkeypatch.delenv("SESSION_DIARY_REMOTES", raising=False)
    monkeypatch.delenv("SESSION_DIARY_ENTRY_TS", raising=False)
    monkeypatch.setenv("SESSION_DIARY_REMOTE_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("SESSION_DIARY_LOG", str(tmp_path / "capture.log"))
    monkeypatch.setenv("CAPTURE_RECORD", str(tmp_path / "records.jsonl"))
    script = tmp_path / "fake_capture.py"
    script.write_text('''import json, os, sys
with open(os.environ["CAPTURE_RECORD"], "a") as out:
    out.write(json.dumps({"event": json.load(sys.stdin),
                          "host": os.environ.get("SESSION_DIARY_HOST"),
                          "ts": os.environ.get("SESSION_DIARY_ENTRY_TS")}) + "\\n")
if os.environ.get("CAPTURE_EXIT", "0") == "0" and not os.environ.get("CAPTURE_NO_OFFSET"):
    from pathlib import Path
    event = json.loads(Path(os.environ["CAPTURE_RECORD"]).read_text().splitlines()[-1])["event"]
    Path(os.environ["SESSION_DIARY_STATE_DIR"]).mkdir(parents=True, exist_ok=True)
    (Path(os.environ["SESSION_DIARY_STATE_DIR"]) / (event["session_id"] + ".json")).write_text(
        json.dumps({"offset": Path(event["transcript_path"]).stat().st_size, "entries": []}))
print("fake capture stdout")
print("fake capture stderr", file=sys.stderr)
sys.exit(int(os.environ.get("CAPTURE_EXIT", "0")))
''')
    monkeypatch.setattr(remote, "CAPTURE_SCRIPT", script)
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        host = argv[-2].split(":", 1)[0]
        source = tmp_path / "source" / host
        if source.exists():
            # rsync -a preserves mtimes and copies only direct transcript children.
            for path in source.glob("*/*.jsonl"):
                destination = Path(argv[-1]) / path.parent.name / path.name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
        return SimpleNamespace(returncode=0, stderr="")

    def transcript(sid="session", host="example-host", text=None, age=3600):
        path = tmp_path / "source" / host / "project" / (sid + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text or '{"cwd":"/example/project","timestamp":"2026-12-08T21:40:05.123Z"}\n')
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def state():
        path = Path(os.environ["SESSION_DIARY_STATE_DIR"]) / "remote-pull" / "state.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def records():
        path = tmp_path / "records.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    return SimpleNamespace(runner=runner, calls=calls, transcript=transcript,
                           state=state, records=records, root=tmp_path,
                           state_dir=Path(os.environ["SESSION_DIARY_STATE_DIR"]))


def test_no_hosts_no_work(setup_pull, monkeypatch, capsys):
    s = setup_pull
    assert remote.pull(all=True, runner=s.runner) == 0
    assert not s.calls
    assert not s.state_dir.exists()
    assert "No remote hosts" in capsys.readouterr().out
    monkeypatch.setattr(remote, "pull", lambda *a, **k: 0)
    assert cli.main(["pull"]) == 0


def test_failure_continues_other_hosts(setup_pull, capsys):
    s = setup_pull
    s.transcript()

    def runner(argv, **kwargs):
        if argv[-2].startswith("example-host-a:"):
            return SimpleNamespace(returncode=12, stderr="first\n" + "x" * 400 + "\n")
        return s.runner(argv, **kwargs)

    assert remote.pull(["example-host-a", "example-host"], all=True, runner=runner) == 1
    assert "example-host/session" in s.state()
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    failed = next(e for e in events if e["event"] == "remote_pull_failed")
    assert failed["host"] == "example-host-a"
    assert failed["returncode"] == 12
    assert failed["stderr"] == "x" * 300


def test_idle_unchanged_and_growing(setup_pull, capsys):
    s = setup_pull
    old = s.transcript()
    s.transcript("active", age=0)
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert len(s.records()) == 1
    assert s.state() == {"example-host/session": {"size": old.stat().st_size}}
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert len(s.records()) == 1
    old = s.transcript(text=old.read_text() + '{"extra":true}\n')
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert len(s.records()) == 2
    assert s.state()["example-host/session"]["size"] == old.stat().st_size
    done = [json.loads(line) for line in capsys.readouterr().err.splitlines()
            if json.loads(line)["event"] == "remote_pull_done"]
    assert done[1]["skipped_idle"] == 1
    assert done[1]["unchanged"] == 1


def test_capture_failure_retries(setup_pull, monkeypatch, capsys):
    s = setup_pull
    path = s.transcript()
    remote.pull(["example-host"], all=True, runner=s.runner)
    previous = s.state()
    path = s.transcript(text=path.read_text() + '{"more":1}\n')
    monkeypatch.setenv("CAPTURE_EXIT", "1")
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert s.state()["example-host/session"]["size"] == previous["example-host/session"]["size"]
    assert '"event": "remote_capture_failed"' in capsys.readouterr().err
    monkeypatch.setenv("CAPTURE_EXIT", "0")
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert s.state()["example-host/session"]["size"] == path.stat().st_size
    assert len(s.records()) == 3


def test_timeout_is_failure(setup_pull, monkeypatch, capsys):
    s = setup_pull
    s.transcript()

    def timeout(argv, **kwargs):
        assert kwargs["timeout"] == 900
        raise subprocess.TimeoutExpired(argv, 900)

    monkeypatch.setattr(remote.subprocess, "run", timeout)
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert s.state()["example-host/session"]["failed"]["count"] == 1
    assert '"event": "remote_capture_failed"' in capsys.readouterr().err


def test_seed_all_and_preserve_capture_state(setup_pull, monkeypatch, capsys):
    s = setup_pull
    old = s.transcript("old-session")
    active = s.transcript("active", age=0)
    s.state_dir.mkdir()
    existing = s.state_dir / "active.json"
    existing.write_text('{"offset": 4, "entries": ["previous"]}')
    before = existing.read_bytes()
    monkeypatch.setattr(remote.subprocess, "run", lambda *a, **k: pytest.fail("capture called"))
    remote.pull(["example-host"], all=True, runner=s.runner, seed=True)
    assert s.state() == {"example-host/old-session": {"size": old.stat().st_size},
                         "example-host/active": {"size": active.stat().st_size},
                         "example-host/.seeded": {"size": 0}}
    assert json.loads((s.state_dir / "old-session.json").read_text()) == {
        "offset": old.stat().st_size, "entries": []}
    assert existing.read_bytes() == before
    assert not s.records()
    assert "seeded 2 transcripts" in capsys.readouterr().out


def test_event_env_metadata_and_logging(setup_pull, monkeypatch):
    s = setup_pull
    s.transcript(text='bad json\n[]\nnull\n{"cwd":3,"timestamp":false}\n'
                 '{"cwd":"/example/first","timestamp":"first"}\n'
                 '{"cwd":"/example/second","timestamp":"2026-12-08T21:40:05.123Z"}\n')
    monkeypatch.setenv("SESSION_DIARY_REMOTES", "example-host")
    remote.pull(all=True, runner=s.runner)
    assert s.records() == [{"event": {
        "session_id": "session", "transcript_path": str(s.root / "mirror/example-host/project/session.jsonl"),
        "cwd": "/example/first", "hook_event_name": "SessionEnd"},
        "host": "example-host", "ts": "2026-12-08T21:40:05.123Z"}]
    assert (s.root / "capture.log").read_text().splitlines() == [
        "fake capture stderr", "fake capture stdout"]


def test_no_metadata_clears_inherited_timestamp(setup_pull, monkeypatch):
    s = setup_pull
    s.transcript(text='[]\n{"timestamp":1}\n')
    monkeypatch.setenv("SESSION_DIARY_ENTRY_TS", "inherited")
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert s.records()[0]["event"]["cwd"] == ""
    assert s.records()[0]["ts"] is None


def test_lock_another_process(setup_pull, capsys):
    s = setup_pull
    (s.state_dir / "remote-pull").mkdir(parents=True)
    code = ('import fcntl, sys; f = open(sys.argv[1], "a"); '
            'fcntl.flock(f, fcntl.LOCK_EX); print("locked", flush=True); sys.stdin.read()')
    with subprocess.Popen([sys.executable, "-c", code, str(s.state_dir / "remote-pull" / "lock")],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        try:
            assert process.stdout.readline().strip() == "locked"
            assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
            assert not s.calls
            assert '"event": "remote_pull_locked"' in capsys.readouterr().err
        finally:
            process.communicate("")
    assert process.returncode == 0


def test_rsync_argv(setup_pull):
    s = setup_pull
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert s.calls == [["rsync", "-a", "--no-links", "--timeout=60", "-e",
                        "ssh -o BatchMode=yes -o ConnectTimeout=10",
                        "--include=/*/", "--include=/*/*.jsonl", "--exclude=*",
                        "example-host:.claude/projects/", str(s.root / "mirror/example-host") + "/"]]


@pytest.mark.parametrize("seed", [False, True])
def test_dry_run_no_checkpoint_or_capture(setup_pull, capsys, seed):
    s = setup_pull
    s.transcript()
    s.transcript("active", age=0)
    remote.pull(["example-host"], all=True, runner=s.runner, dry_run=True, seed=seed)
    assert len(s.calls) == 1
    assert not s.records()
    assert not list(s.state_dir.glob("*.json"))
    assert ("would seed 2 transcripts" if seed else "Would capture example-host/session") in capsys.readouterr().out


def test_log_open_failure_keeps_sessions_retryable(setup_pull, monkeypatch, capsys):
    s = setup_pull
    s.transcript("first")
    s.transcript("second")
    monkeypatch.setenv("SESSION_DIARY_LOG", str(s.root / "missing" / "capture.log"))
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
    assert all(v["failed"]["count"] == 1 for v in s.state().values())
    assert not s.records()
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert len([e for e in events if e["event"] == "remote_capture_failed"]) == 2
    assert events[-1]["event"] == "remote_pull_done"


def test_oldest_first_direct_files_only(setup_pull):
    s = setup_pull
    newest = s.transcript("newest", age=2000)
    s.transcript("oldest", age=4000)
    nested = newest.parent / "subagents" / "nested.jsonl"
    nested.parent.mkdir()
    nested.write_text('{}\n')
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert [r["event"]["session_id"] for r in s.records()] == ["oldest", "newest"]


def test_cli_options_override_env_even_without_ledger(setup_pull, monkeypatch):
    monkeypatch.setenv("SESSION_DIARY_LEDGER", "0")
    calls = []
    monkeypatch.setattr(remote, "pull", lambda *a, **k: calls.append((a, k)) or 0)
    assert cli.main(["pull", "--host", "example-host", "--host", "example-host-b",
                     "--seed", "--idle-minutes", "42", "--dry-run"]) == 0
    assert calls == [((["example-host", "example-host-b"],), {
        "seed": True, "all": False, "idle_minutes": 42, "dry_run": True})]


@pytest.mark.parametrize("host", ["../escape", "-option", "example-host:/path"])
def test_reject_unsafe_host_aliases(setup_pull, host):
    with pytest.raises(ValueError):
        remote.pull([host], all=True, runner=setup_pull.runner)
    assert not setup_pull.calls


def test_pull_state_survives_capture_pruning(setup_pull):
    s = setup_pull
    s.transcript()
    remote.pull(["example-host"], seed=True, runner=s.runner)
    checkpoint = s.state_dir / "remote-pull" / "state.json"
    assert checkpoint.exists()
    assert (checkpoint.parent.stat().st_mode & 0o777) == 0o700
    assert (s.state_dir.stat().st_mode & 0o777) == 0o700
    assert (checkpoint.parent / "lock").exists()
    past = time.time() - 31 * 86400
    os.utime(checkpoint, (past, past))
    capture.prune_state()
    assert checkpoint.exists()
    assert (s.state_dir / "session.json").exists()


def test_unseeded_host_is_guarded_per_host(setup_pull, capsys):
    s = setup_pull
    s.transcript()
    s.transcript(host="example-host-b")
    remote.pull(["example-host-b"], seed=True, runner=s.runner)
    s.transcript(host="example-host-b", text='{"extra":true}\n' * 20)
    assert remote.pull(["example-host", "example-host-b"], runner=s.runner) == 2
    output = capsys.readouterr()
    assert "example-host: not seeded yet; run diary pull --host example-host --seed first (or --all to digest everything)" in output.out
    assert '"event": "remote_pull_unseeded"' in output.err
    assert [r["host"] for r in s.records()] == ["example-host-b"]


def test_all_bypasses_first_contact_guard(setup_pull, monkeypatch):
    s = setup_pull
    s.transcript()
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert len(s.records()) == 1
    options = []
    monkeypatch.setattr(remote, "pull", lambda *a, **k: options.append(k) or 0)
    assert cli.main(["pull", "--host", "example-host", "--all"]) == 0
    assert options[0]["all"] is True


@pytest.mark.parametrize("seed", [False, True])
def test_rsync_failure_reports_and_does_not_checkpoint(setup_pull, capsys, seed):
    s = setup_pull
    s.transcript()
    def fail(argv, **kwargs):
        s.runner(argv, **kwargs)  # Leave a stale mirror behind.
        return SimpleNamespace(returncode=12, stderr="first\nconnection lost\n")
    assert remote.pull(["example-host"], seed=seed, runner=fail) == 1
    assert not s.state()
    assert not s.records()
    assert "example-host: pull failed (rsync exit 12): connection lost" in capsys.readouterr().out
    assert not (s.state_dir / "session.json").exists()


def test_unseeded_exit_takes_precedence_over_transfer_failure(setup_pull):
    s = setup_pull
    def runner(argv, **kwargs):
        if argv[-2].startswith("example-host-b:"):
            return SimpleNamespace(returncode=12, stderr="failed")
        return s.runner(argv, **kwargs)
    assert remote.pull(["example-host", "example-host-b"], runner=runner) == 2


@pytest.mark.parametrize("code", [23, 24])
def test_partial_transfer_selects_transcripts(setup_pull, capsys, code):
    s = setup_pull
    s.transcript()
    def partial(argv, **kwargs):
        s.runner(argv, **kwargs)
        return SimpleNamespace(returncode=code, stderr="partial")
    assert remote.pull(["example-host"], all=True, runner=partial) == 0
    assert s.state()["example-host/session"]["size"] > 0
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert any(e["event"] == "remote_pull_partial" and e["returncode"] == code for e in events)


@pytest.mark.parametrize("code", [23, 24])
def test_partial_transfer_fails_a_seed(setup_pull, code):
    # A transcript missed by the seed would later be digested as a new session.
    s = setup_pull
    s.transcript()
    def partial(argv, **kwargs):
        s.runner(argv, **kwargs)
        return SimpleNamespace(returncode=code, stderr="partial")
    assert remote.pull(["example-host"], seed=True, runner=partial) == 1
    assert s.state() == {}


def test_digest_failure_exit_3_is_never_given_up(setup_pull, monkeypatch):
    s = setup_pull
    s.transcript()
    monkeypatch.setenv("CAPTURE_EXIT", "3")
    for _ in range(5):
        assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
    assert "example-host/session" not in s.state()
    assert len(s.records()) == 5
    monkeypatch.setenv("CAPTURE_EXIT", "0")
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert s.state()["example-host/session"]["size"] > 0


def test_seed_of_empty_host_still_counts_as_seeded(setup_pull):
    s = setup_pull
    assert remote.pull(["example-host"], seed=True, runner=s.runner) == 0
    s.transcript()
    assert remote.pull(["example-host"], runner=s.runner) == 0
    assert len(s.records()) == 1


@pytest.mark.parametrize("offset", [None, 4])
def test_older_capture_zero_exit_without_offset_retries_and_gives_up(setup_pull, monkeypatch, capsys, offset):
    s = setup_pull
    path = s.transcript()
    monkeypatch.setenv("CAPTURE_NO_OFFSET", "1")
    if offset is not None:
        s.state_dir.mkdir()
        (s.state_dir / "session.json").write_text(json.dumps({"offset": offset, "entries": []}))
    for count in range(1, 4):
        assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
        value = s.state()["example-host/session"]
        if count < 3:
            assert value["size"] == 0
            assert value["failed"] == {"size": path.stat().st_size, "count": count}
    assert value["size"] == path.stat().st_size
    assert remote.pull(["example-host"], runner=s.runner) == 0
    assert len(s.records()) == 3
    out = capsys.readouterr()
    assert "remote_capture_gave_up" in out.err
    assert "example-host/session: gave up" in out.out


def test_failure_size_change_resets_counter_and_success_clears_it(setup_pull, monkeypatch):
    s = setup_pull
    path = s.transcript()
    monkeypatch.setenv("CAPTURE_EXIT", "1")
    for _ in range(2):
        remote.pull(["example-host"], all=True, runner=s.runner)
    s.transcript(text=path.read_text() + '{}\n')
    remote.pull(["example-host"], runner=s.runner)
    assert s.state()["example-host/session"]["failed"]["count"] == 1
    monkeypatch.setenv("CAPTURE_EXIT", "0")
    assert remote.pull(["example-host"], runner=s.runner) == 0
    assert s.state()["example-host/session"] == {"size": path.stat().st_size}


def test_capture_receives_strict_exit_environment(setup_pull, monkeypatch):
    s = setup_pull
    s.transcript()
    def run(argv, **kwargs):
        assert kwargs["env"]["SESSION_DIARY_STRICT_EXIT"] == "1"
        return SimpleNamespace(returncode=3)
    monkeypatch.setattr(remote.subprocess, "run", run)
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 1


def test_shared_default_state_dir(setup_pull, monkeypatch):
    s = setup_pull
    monkeypatch.delenv("SESSION_DIARY_STATE_DIR")
    monkeypatch.setenv("HOME", str(s.root))
    s.transcript()
    remote.pull(["example-host"], seed=True, runner=s.runner)
    assert (s.root / ".local/state/claude-session-diary/remote-pull/state.json").exists()


@pytest.mark.parametrize("kind", ["host", "project", "transcript", "name"])
def test_untrusted_mirror_paths_are_skipped(setup_pull, capsys, kind):
    s = setup_pull
    target = s.root / "target"
    (target / "project").mkdir(parents=True)
    (target / "project/session.jsonl").write_text('{}\n')
    mirror = s.root / "mirror/example-host"
    mirror.parent.mkdir(parents=True)
    if kind == "host":
        mirror.symlink_to(target, target_is_directory=True)
    else:
        mirror.mkdir()
        if kind == "project":
            (mirror / "project").symlink_to(target / "project", target_is_directory=True)
        else:
            (mirror / "project").mkdir()
            if kind == "transcript":
                (mirror / "project/session.jsonl").symlink_to(target / "project/session.jsonl")
            else:
                (mirror / "project/bad.name.jsonl").write_text('{}\n')
    assert remote.pull(["example-host"], all=True, idle_minutes=0,
                       runner=lambda *a, **k: SimpleNamespace(returncode=0, stderr="")) == 0
    assert not s.records()
    assert not s.state()
    if kind == "name":
        assert "remote_skipped_name" in capsys.readouterr().err


def test_seed_dry_run_counts_active_and_writes_no_state(setup_pull, capsys):
    s = setup_pull
    s.transcript()
    s.transcript("active", age=0)
    assert remote.pull(["example-host"], seed=True, dry_run=True, runner=s.runner) == 0
    assert "example-host: would seed 2 transcripts" in capsys.readouterr().out
    assert not s.state_dir.exists()
    assert not (s.root / "mirror").exists()


@pytest.mark.parametrize("legacy_location", [False, True])
def test_legacy_integer_state_migrates(setup_pull, legacy_location):
    s = setup_pull
    path = s.transcript()
    directory = s.state_dir / "remote-pull"
    directory.mkdir(parents=True)
    checkpoint = s.state_dir / "remote-pull.json" if legacy_location else directory / "state.json"
    # Flat legacy state must migrate even when every transcript is unchanged.
    size = path.stat().st_size if legacy_location else 1
    checkpoint.write_text(json.dumps({"example-host/session": size}))
    past = time.time() - 31 * 86400
    os.utime(checkpoint, (past, past))
    assert remote.pull(["example-host"], runner=s.runner) == 0
    capture.prune_state()
    assert s.state()["example-host/session"] == {"size": path.stat().st_size}
    if legacy_location:
        assert not s.records()
        assert not (s.state_dir / "remote-pull.json").exists()
        assert (s.state_dir / "remote-pull.json.migrated").exists()


def test_headless_sessions_are_marked_done_without_capture(setup_pull):
    s = setup_pull
    s.transcript(sid="briefing", text='{"cwd":"/example","entrypoint":"sdk-cli","timestamp":"2026-12-09T08:00:00Z"}\n')
    s.transcript(sid="interactive", text='{"cwd":"/example","entrypoint":"cli","timestamp":"2026-12-09T08:00:00Z"}\n')
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert [r["event"]["session_id"] for r in s.records()] == ["interactive"]
    assert s.state()["example-host/briefing"]["size"] > 0
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert len(s.records()) == 1


def test_headless_session_resumed_interactively_is_captured(setup_pull):
    s = setup_pull
    s.transcript(sid="resumed", text='{"cwd":"/example","entrypoint":"sdk-cli","timestamp":"2026-12-09T08:00:00Z"}\n'
                                      '{"entrypoint":"cli","timestamp":"2026-12-09T09:00:00Z"}\n')
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert [r["event"]["session_id"] for r in s.records()] == ["resumed"]
