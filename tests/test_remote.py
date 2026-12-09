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
import state_paths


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
            # Mirror mtimes and copy only direct transcript children.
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


def test_private_permissions_and_umask_restored(setup_pull):
    s = setup_pull
    s.transcript()
    s.state_dir.mkdir(mode=0o755)
    mirror = s.root / "mirror"
    mirror.mkdir(mode=0o755)
    (mirror / "example-host").mkdir(mode=0o755)
    previous = os.umask(0o022)
    try:
        assert remote.pull(["example-host"], seed=True, runner=s.runner) == 0
        current = os.umask(0o022)
        assert current == 0o022
        for path in (mirror, mirror / "example-host", s.state_dir,
                     s.state_dir / "remote-pull"):
            assert path.stat().st_mode & 0o777 == 0o700
        for path in (s.state_dir / "session.json", s.root / "capture.log",
                     s.state_dir / "remote-pull/state.json", s.state_dir / "remote-pull/lock"):
            assert path.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(previous)


def test_rsync_absolute_destination_separator_and_timeout(setup_pull, monkeypatch, capsys):
    s = setup_pull
    monkeypatch.chdir(s.root)
    monkeypatch.setenv("SESSION_DIARY_REMOTE_DIR", "-backup:mirror")
    def runner(argv, **kwargs):
        assert argv[-3] == "--"
        assert Path(argv[-1]).is_absolute()
        assert kwargs["timeout"] == 1800
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
    assert remote.pull(["example-host"], all=True, runner=runner) == 1
    assert not s.state()
    assert '"event": "remote_pull_failed"' in capsys.readouterr().err


def test_exit3_gives_up_after_48h(setup_pull, monkeypatch, capsys):
    s = setup_pull
    path = s.transcript()
    clock = time.time()
    monkeypatch.setattr(remote.time, "time", lambda: clock)
    monkeypatch.setenv("CAPTURE_EXIT", "3")
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
    clock += 48 * 3600 - 1
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
    assert s.state()["example-host/session"]["size"] == 0
    clock += 1
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
    assert s.state()["example-host/session"] == {"size": path.stat().st_size}
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    # The give-up follows a third, failed attempt, never a skipped one.
    assert len(s.records()) == 3
    output = capsys.readouterr()
    assert '"reason": "exit3_48h"' in output.err
    assert "gave up" in output.out


def test_exit3_offline_gap_still_retries(setup_pull, monkeypatch):
    s = setup_pull
    path = s.transcript()
    clock = time.time()
    monkeypatch.setattr(remote.time, "time", lambda: clock)
    monkeypatch.setenv("CAPTURE_EXIT", "3")
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
    # Both machines were off for three days; the usage limit has since reset.
    clock += 72 * 3600
    monkeypatch.setenv("CAPTURE_EXIT", "0")
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert len(s.records()) == 2
    assert s.state()["example-host/session"]["size"] == path.stat().st_size


@pytest.mark.parametrize("reset", ["growth", "success", "other_failure"])
def test_exit3_window_resets(setup_pull, monkeypatch, reset):
    s = setup_pull
    path = s.transcript()
    clock = time.time()
    monkeypatch.setattr(remote.time, "time", lambda: clock)
    monkeypatch.setenv("CAPTURE_EXIT", "3")
    remote.pull(["example-host"], all=True, runner=s.runner)
    clock += 47 * 3600
    if reset == "growth":
        s.transcript(text=path.read_text() + '{}\n')
    else:
        monkeypatch.setenv("CAPTURE_EXIT", "0" if reset == "success" else "1")
        remote.pull(["example-host"], all=True, runner=s.runner)
        monkeypatch.setenv("CAPTURE_EXIT", "3")
        if reset == "success":
            s.transcript(text=path.read_text() + '{}\n')
    remote.pull(["example-host"], all=True, runner=s.runner)
    clock += 2 * 3600
    remote.pull(["example-host"], all=True, runner=s.runner)
    assert s.state()["example-host/session"]["size"] < path.stat().st_size
    assert s.state()["example-host/session"]["exit3"]["first_failure"] == clock - 2 * 3600


@pytest.mark.parametrize("change", ["shrink", "active"])
def test_exit3_size_reset_before_unchanged_or_idle_skip(setup_pull, monkeypatch, change):
    s = setup_pull
    path = s.transcript()
    original = path.read_text()
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    completed = path.stat().st_size
    grown = original + '{}\n'
    clock = time.time()
    monkeypatch.setattr(remote.time, "time", lambda: clock)
    monkeypatch.setenv("CAPTURE_EXIT", "3")
    s.transcript(text=grown)
    assert remote.pull(["example-host"], runner=s.runner) == 1
    clock += 24 * 3600
    s.transcript(text=original if change == "shrink" else grown + '{}\n',
                 age=3600 if change == "shrink" else 0)
    assert remote.pull(["example-host"], runner=s.runner) == 0
    assert "exit3" not in s.state()["example-host/session"]
    clock += 25 * 3600
    s.transcript(text=grown)
    assert remote.pull(["example-host"], runner=s.runner) == 1
    assert s.state()["example-host/session"]["size"] == completed
    assert s.state()["example-host/session"]["exit3"]["first_failure"] == clock


def test_pruned_capture_checkpoint_restored_before_capture(setup_pull, monkeypatch):
    s = setup_pull
    path = s.transcript()
    remote.pull(["example-host"], seed=True, runner=s.runner)
    size = path.stat().st_size
    checkpoint = s.state_dir / "session.json"
    checkpoint.unlink()
    s.transcript(text=path.read_text() + '{}\n')
    def run(argv, **kwargs):
        assert checkpoint.exists(), "pruned checkpoint must be restored before capture"
        assert json.loads(checkpoint.read_text()) == {"offset": size, "entries": []}
        return SimpleNamespace(returncode=3)
    monkeypatch.setattr(remote.subprocess, "run", run)
    assert remote.pull(["example-host"], runner=s.runner) == 1


@pytest.mark.parametrize("records,headless", [
    ([{"type": "user", "entrypoint": "sdk-cli"}, {"type": "assistant"}], False),
    ([{"type": "user", "entrypoint": "sdk-cli"}, {"type": "assistant", "entrypoint": "sdk-cli"},
      {"type": "summary", "entrypoint": "cli"}], True),
    ([{"type": "summary", "entrypoint": "sdk-cli"}], False),
])
def test_headless_requires_every_message_entrypoint(tmp_path, records, headless):
    path = tmp_path / "session.jsonl"
    path.write_text(''.join(json.dumps(r) + '\n' for r in records))
    assert remote.transcript_context(path)[2] is headless


def test_dry_run_reports_headless(setup_pull, capsys):
    s = setup_pull
    s.transcript(text='{"type":"user","entrypoint":"sdk-cli"}\n')
    assert remote.pull(["example-host"], all=True, dry_run=True, runner=s.runner) == 0
    output = capsys.readouterr().out
    assert "Would skip headless example-host/session" in output
    assert "Would capture" not in output
    assert not s.records() and not s.state()


@pytest.mark.parametrize("cwd", [None, ""])
def test_empty_remote_context_and_timestamp(setup_pull, cwd):
    s = setup_pull
    record = {"type": "user", "timestamp": "2026-12-08T21:40:05Z"}
    if cwd is not None:
        record["cwd"] = cwd
    s.transcript(text=json.dumps(record) + '\n{"timestamp":""}\n')
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert s.records()[0]["event"]["cwd"] == ""
    assert s.records()[0]["ts"] == "2026-12-08T21:40:05Z"


@pytest.mark.parametrize("stage", ["stat", "read"])
@pytest.mark.parametrize("error", [OSError, UnicodeDecodeError, ValueError])
def test_transcript_errors_continue(setup_pull, monkeypatch, capsys, stage, error):
    s = setup_pull
    s.transcript("broken")
    s.transcript("good")
    s.transcript("other", host="example-host-b")
    exc = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid") if error is UnicodeDecodeError else error("broken")
    original = Path.stat if stage == "stat" else remote.transcript_context
    scanning = False
    def runner(argv, **kwargs):
        nonlocal scanning
        scanning = False
        result = s.runner(argv, **kwargs)
        scanning = True
        return result
    def fail(path, *args, **kwargs):
        if scanning and path.name == "broken.jsonl" and "mirror" in path.parts:
            raise exc
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path if stage == "stat" else remote,
                        "stat" if stage == "stat" else "transcript_context", fail)
    assert remote.pull(["example-host", "example-host-b"], all=True, runner=runner) == 1
    assert {r["event"]["session_id"] for r in s.records()} == {"good", "other"}
    output = capsys.readouterr()
    events = [json.loads(line) for line in output.err.splitlines()]
    failure = next(e for e in events if e["event"] == "remote_transcript_error")
    assert failure["key"] == "example-host/broken"
    assert failure["error_type"] == error.__name__
    assert "example-host/broken" not in s.state()


@pytest.mark.parametrize("content", ['{', '[]', '{"example-host/session": {"size": "bad"}}'])
def test_corrupt_pull_state_aborts_untouched(setup_pull, capsys, content):
    s = setup_pull
    directory = s.state_dir / "remote-pull"
    directory.mkdir(parents=True)
    path = directory / "state.json"
    path.write_text(content)
    before = {p: (p.read_bytes(), p.stat().st_mode) for p in directory.rglob('*') if p.is_file()}
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
    assert {p: (p.read_bytes(), p.stat().st_mode) for p in before} == before
    assert set(directory.iterdir()) == {path}
    assert not s.calls and not s.records()
    output = capsys.readouterr()
    assert "state" in output.out.lower()
    assert "remote_pull_state_error" in output.err


def test_empty_directory_env_uses_defaults(setup_pull, monkeypatch):
    s = setup_pull
    monkeypatch.setenv("HOME", str(s.root))
    monkeypatch.setenv("SESSION_DIARY_STATE_DIR", "")
    monkeypatch.setenv("SESSION_DIARY_REMOTE_DIR", "")
    assert state_paths.state_dir() == s.root / ".local/state/claude-session-diary"
    assert remote.pull(["example-host"], seed=True, runner=s.runner) == 0
    assert Path(s.calls[0][-1]) == s.root / ".local/share/claude-session-diary/remote/example-host"


@pytest.mark.parametrize("hosts", [["example-host", "example-host-b"], ["example-host-b", "example-host"]])
def test_guard_before_transfer_and_exit_precedence(setup_pull, hosts):
    s = setup_pull
    remote.pull(["example-host-b"], seed=True, runner=s.runner)
    s.calls.clear()
    def runner(argv, **kwargs):
        s.calls.append(argv)
        return SimpleNamespace(returncode=12, stderr="offline")
    assert remote.pull(hosts, runner=runner) == 2
    assert len(s.calls) == 1
    assert s.calls[0][-2].startswith("example-host-b:")


@pytest.mark.parametrize("cwd", [None, "", "/home/you/project"])
def test_real_capture_pipeline(setup_pull, monkeypatch, cwd):
    s = setup_pull
    monkeypatch.setattr(remote, "CAPTURE_SCRIPT", Path(capture.__file__))
    monkeypatch.setenv("HOME", str(s.root))
    monkeypatch.setenv("SESSION_DIARY_LEDGER", "0")
    monkeypatch.delenv(capture.RECURSION_GUARD, raising=False)
    for name in ("SESSION_DIARY_HOST", "SESSION_DIARY_STRICT_EXIT", "SESSION_DIARY_METADATA"):
        monkeypatch.delenv(name, raising=False)
    binary_dir = s.root / "bin"
    binary_dir.mkdir()
    executable = binary_dir / "claude"
    executable.write_text(f'#!{sys.executable}\n' + '''import os, pathlib, sys
with (pathlib.Path.home() / "claude-calls").open("a") as out:
    out.write("call\\n")
sys.stdin.read()
if os.environ.get("FAKE_CLAUDE_FAIL"):
    sys.exit(1)
print("Fixed the session digest.")
''')
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(binary_dir) + os.pathsep + os.environ["PATH"])
    record = {"type": "user", "timestamp": "2026-12-08T21:40:05.12Z",
              "message": {"content": "Implement the feature"}}
    if cwd is not None:
        record["cwd"] = cwd
    path = s.transcript(text=json.dumps(record) + '\n')
    previous = os.umask(0o022)
    try:
        assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    finally:
        os.umask(previous)
    checkpoint = s.state_dir / "session.json"
    before = checkpoint.read_bytes()
    assert json.loads(before)["offset"] == path.stat().st_size
    # Built directly: Python 3.10 fromisoformat rejects a 2-digit fraction.
    import datetime as _dt
    local = _dt.datetime(2026, 12, 8, 21, 40, 5, 120000, tzinfo=_dt.timezone.utc).astimezone()
    diary_path = s.root / "diary" / f"{local:%Y-%m-%d}.md"
    body = diary_path.read_text()
    slug = "project" if cwd else "unknown"
    assert f"## {local:%H:%M} — {slug} @example-host\n" in body
    assert body.count('\n## ') == 1
    for private in (diary_path, checkpoint, s.root / "capture.log"):
        assert private.stat().st_mode & 0o777 == 0o600
    assert remote.pull(["example-host"], runner=s.runner) == 0
    assert (s.root / "claude-calls").read_text().splitlines() == ["call"]
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "1")
    s.transcript(text=path.read_text() + json.dumps({**record, "message": {"content": "More work"}}) + '\n')
    assert remote.pull(["example-host"], runner=s.runner) == 1
    assert checkpoint.read_bytes() == before
    assert s.state()["example-host/session"]["size"] == json.loads(before)["offset"]
    assert diary_path.read_text() == body
    assert len((s.root / "claude-calls").read_text().splitlines()) == 2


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
    assert s.calls == [["rsync", "-rt", "--no-links", "--chmod=Du=rwx,Dgo=,Fu=rw,Fgo=", "--timeout=60", "-e",
                        "ssh -o BatchMode=yes -o ConnectTimeout=10",
                        "--include=/*/", "--include=/*/*.jsonl", "--exclude=*", "--",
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
    for _ in range(4):
        assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
        assert not s.state()
    assert not s.records()
    assert not list(s.state_dir.glob("*.json"))
    output = capsys.readouterr()
    assert "Cannot open capture log" in output.out
    events = [json.loads(line) for line in output.err.splitlines()]
    assert len([e for e in events if e["event"] == "remote_log_open_failed"]) == 4
    assert not any(e["event"] == "remote_capture_failed" for e in events)
    (s.root / "missing").mkdir()
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert len(s.records()) == 2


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
    assert remote.pull(["example-host"], seed=seed, all=True, runner=fail) == 1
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


def test_digest_failure_exit_3_retries_within_48h(setup_pull, monkeypatch):
    s = setup_pull
    s.transcript()
    monkeypatch.setenv("CAPTURE_EXIT", "3")
    for _ in range(5):
        assert remote.pull(["example-host"], all=True, runner=s.runner) == 1
    assert s.state()["example-host/session"]["size"] == 0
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
    s.transcript(sid="briefing", text='{"type":"user","cwd":"/example","entrypoint":"sdk-cli","timestamp":"2026-12-09T08:00:00Z"}\n')
    s.transcript(sid="interactive", text='{"type":"user","cwd":"/example","entrypoint":"cli","timestamp":"2026-12-09T08:00:00Z"}\n')
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert [r["event"]["session_id"] for r in s.records()] == ["interactive"]
    assert s.state()["example-host/briefing"]["size"] > 0
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert len(s.records()) == 1


def test_headless_session_resumed_interactively_is_captured(setup_pull):
    s = setup_pull
    s.transcript(sid="resumed", text='{"type":"user","cwd":"/example","entrypoint":"sdk-cli","timestamp":"2026-12-09T08:00:00Z"}\n'
                 '{"type":"user","entrypoint":"cli","timestamp":"2026-12-09T09:00:00Z"}\n')
    assert remote.pull(["example-host"], all=True, runner=s.runner) == 0
    assert [r["event"]["session_id"] for r in s.records()] == ["resumed"]
