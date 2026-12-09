"""Pull idle remote transcripts through the normal synchronous capture pipeline."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import stat as stat_module
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, nullcontext

from state_paths import state_dir as resolve_state_dir


CAPTURE_SCRIPT = Path(__file__).resolve().with_name("capture.py")


def mirror_root():
    return Path(os.environ.get("SESSION_DIARY_REMOTE_DIR") or
                "~/.local/share/claude-session-diary/remote").expanduser()


def log(event, **fields):
    print(json.dumps({"ts": dt.datetime.now().isoformat(timespec="seconds"),
                      "event": event, **fields}), file=sys.stderr, flush=True)


def _atomic_json(path, value):
    fd, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def transcript_context(path):
    """Stream JSON objects: first cwd, last timestamp, and whether the session was headless."""
    cwd = None
    timestamp = None
    has_messages = False
    headless = True
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            if cwd is None and isinstance(item.get("cwd"), str):
                cwd = item["cwd"]
            if item.get("type") in ("user", "assistant"):
                has_messages = True
                headless = headless and item.get("entrypoint") == "sdk-cli"
            if isinstance(item.get("timestamp"), str) and item["timestamp"]:
                timestamp = item["timestamp"]
    # `claude -p` runs (scripts, scheduled briefings) record entrypoint "sdk-cli";
    # one later resumed interactively also has "cli" lines and is kept.
    return cwd if cwd is not None else "", timestamp, has_messages and headless


def _offset(path):
    try:
        return max(0, int(json.loads(path.read_text(encoding="utf-8")).get("offset", 0)))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def _load_pull_state(path):
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(values, dict):
        raise ValueError("pull state must be an object")
    # Earlier pulls stored just the completed byte count.
    state = {key: {"size": value} if isinstance(value, int) else value
             for key, value in values.items()}
    for value in state.values():
        if not isinstance(value, dict) or not isinstance(value.get("size"), int) or value["size"] < 0:
            raise ValueError("invalid pull size")
        for field in ("failed", "exit3"):
            if field in value:
                failure = value[field]
                if (not isinstance(failure, dict) or not isinstance(failure.get("size"), int)
                        or not isinstance(failure.get("count" if field == "failed" else "first_failure"),
                                          int if field == "failed" else (int, float))):
                    raise ValueError("invalid pull failure state")
    return state


def _private_dir(path):
    missing = []
    parent = path
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    for directory in [path, *missing]:
        directory.chmod(0o700)


def pull(hosts=None, *, seed=False, all=False, idle_minutes=30, dry_run=False,
         runner=subprocess.run, capture_script=None):
    previous_umask = os.umask(0o077)
    try:
        with ExitStack() as stack:
            return _pull(hosts, seed=seed, all=all, idle_minutes=idle_minutes,
                         dry_run=dry_run, runner=runner, capture_script=capture_script, stack=stack)
    finally:
        os.umask(previous_umask)


def _pull(hosts, *, seed, all, idle_minutes, dry_run, runner, capture_script, stack):
    hosts = list(dict.fromkeys(hosts or os.environ.get("SESSION_DIARY_REMOTES", "").split()))
    if not hosts:
        print("No remote hosts configured.")
        return 0
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", h) for h in hosts):
        raise ValueError("Remote hosts must be SSH host aliases without paths or options")
    root = mirror_root()
    state_dir = resolve_state_dir()
    pull_dir = state_dir / "remote-pull"
    state_path = pull_dir / "state.json"
    source = state_path if state_path.exists() else state_dir / "remote-pull.json"
    try:
        _load_pull_state(source)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        log("remote_pull_state_error", error_type=type(exc).__name__, error=str(exc))
        print(f"Cannot read pull state: {exc}")
        return 1
    capture_output = None
    logfile = os.environ.get("SESSION_DIARY_LOG")
    if logfile and not dry_run:
        try:
            capture_output = stack.enter_context(open(logfile, "a", encoding="utf-8"))
        except OSError as exc:
            log("remote_log_open_failed", error_type=type(exc).__name__, error=str(exc))
            print(f"Cannot open capture log: {exc}")
            return 1
    if not dry_run:
        _private_dir(state_dir)
        _private_dir(pull_dir)
    # Dry runs transfer into a disposable mirror and leave persistent state alone.
    with (tempfile.TemporaryDirectory(prefix="diary-pull-") if dry_run else nullcontext(None)) as scratch:
        if dry_run:
            root = Path(scratch)
        with (nullcontext(None) if dry_run else (pull_dir / "lock").open("a")) as lock:
            if lock is not None:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    log("remote_pull_locked")
                    return 0
            state_path = pull_dir / "state.json"
            # Read the former location once if upgrading an existing pull.
            source = state_path if state_path.exists() else state_dir / "remote-pull.json"
            try:
                state = _load_pull_state(source)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                log("remote_pull_state_error", error_type=type(exc).__name__, error=str(exc))
                print(f"Cannot read pull state: {exc}")
                return 1
            if not dry_run and source != state_path and source.exists():
                _atomic_json(state_path, state)
                # Keep the old file out of the lookup path once migrated.
                source.rename(source.with_name(source.name + ".migrated"))
            log("remote_pull_start", hosts=hosts)
            status = 0
            for host in hosts:
                seeded_marker = f"{host}/.seeded"  # stems never contain a dot
                if not seed and not all and seeded_marker not in state and not any(
                        key.startswith(host + "/") for key in state):
                    print(f"{host}: not seeded yet; run diary pull --host {host} --seed first (or --all to digest everything)")
                    log("remote_pull_unseeded", host=host)
                    status = 2
                    continue
                destination = root / host
                if root.is_symlink() or destination.is_symlink():
                    continue
                _private_dir(root)
                _private_dir(destination)
                destination = destination.absolute()
                argv = ["rsync", "-rt", "--no-links", "--chmod=Du=rwx,Dgo=,Fu=rw,Fgo=", "--timeout=60", "-e",
                        "ssh -o BatchMode=yes -o ConnectTimeout=10",
                        "--include=/*/", "--include=/*/*.jsonl", "--exclude=*", "--",
                        f"{host}:.claude/projects/", str(destination) + "/"]
                try:
                    result = runner(argv, capture_output=True, text=True, timeout=1800)
                    returncode, stderr = result.returncode, result.stderr or ""
                except (OSError, subprocess.TimeoutExpired) as exc:
                    returncode, stderr = -1, str(exc)
                if returncode in (23, 24) and not seed:
                    log("remote_pull_partial", host=host, returncode=returncode)
                elif returncode:
                    # A seed must see every transcript, or a skipped old one is later
                    # digested as new; so partial transfers fail a seed.
                    lines = stderr.splitlines()
                    last = lines[-1] if lines else ""
                    log("remote_pull_failed", host=host, returncode=returncode, stderr=last[:300])
                    print(f"{host}: pull failed (rsync exit {returncode}): {last}")
                    status = max(status, 1)
                    continue
                captured = skipped_idle = unchanged = seeded = skipped_headless = 0
                cutoff = time.time() - idle_minutes * 60
                paths = []
                for project in destination.iterdir():
                    if project.is_symlink() or not project.is_dir():
                        continue
                    for path in project.glob("*.jsonl"):
                        try:
                            if path.is_symlink():
                                continue
                            info = path.stat()
                            if not stat_module.S_ISREG(info.st_mode):
                                continue
                            if not re.fullmatch(r"[A-Za-z0-9_-]+", path.stem):
                                log("remote_skipped_name", host=host, name=path.name)
                                continue
                            paths.append((path, info))
                        except (OSError, UnicodeDecodeError, ValueError) as exc:
                            log("remote_transcript_error", key=f"{host}/{path.stem}", error_type=type(exc).__name__)
                            status = max(status, 1)
                for path, stat in sorted(paths, key=lambda item: (item[1].st_mtime, str(item[0]))):
                    key = f"{host}/{path.stem}"
                    size = stat.st_size
                    capture_state = state_dir / (path.stem + ".json")
                    if seed:
                        seeded += 1
                        if not dry_run:
                            try:
                                with capture_state.open("x", encoding="utf-8") as stream:
                                    json.dump({"offset": size, "entries": []}, stream)
                            except FileExistsError:
                                pass
                            state[key] = {"size": size}
                        continue
                    value = state.get(key, {"size": 0})
                    if "exit3" in value and value["exit3"]["size"] != size:
                        value = {field: content for field, content in value.items() if field != "exit3"}
                        if not dry_run:
                            state[key] = value
                            _atomic_json(state_path, state)
                    if stat.st_mtime > cutoff:
                        skipped_idle += 1
                        continue
                    if size <= value["size"]:
                        unchanged += 1
                        continue
                    try:
                        cwd, timestamp, headless = transcript_context(path)
                    except (OSError, UnicodeDecodeError, ValueError) as exc:
                        log("remote_transcript_error", key=key, error_type=type(exc).__name__)
                        status = max(status, 1)
                        continue
                    if dry_run:
                        action = "skip headless" if headless else "capture"
                        print(f"Would {action} {key} ({size} bytes): {path}")
                        continue
                    if headless:
                        # Automated runs are not sessions to remember, and a digest
                        # of one tends to follow its prompt instead of summarising.
                        state[key] = {"size": size}
                        _atomic_json(state_path, state)
                        skipped_headless += 1
                        log("remote_skipped_headless", key=key, size=size)
                        continue
                    exit3 = value.get("exit3", {})
                    if value["size"] > 0 and not capture_state.exists():
                        _atomic_json(capture_state, {"offset": value["size"], "entries": []})
                    event = {"session_id": path.stem, "transcript_path": str(path),
                             "cwd": cwd, "hook_event_name": "SessionEnd"}
                    env = dict(os.environ, SESSION_DIARY_HOST=host,
                               SESSION_DIARY_STATE_DIR=str(state_dir), SESSION_DIARY_STRICT_EXIT="1")
                    env.pop("SESSION_DIARY_ENTRY_TS", None)
                    if timestamp is not None:
                        env["SESSION_DIARY_ENTRY_TS"] = timestamp
                    before = _offset(capture_state)
                    try:
                        result = subprocess.run(
                            [sys.executable, str(capture_script or CAPTURE_SCRIPT)],
                            input=json.dumps(event), text=True, env=env,
                            stdout=capture_output, stderr=capture_output, timeout=900)
                        returncode = result.returncode
                    except (subprocess.TimeoutExpired, OSError):
                        returncode = -1
                    if returncode == 3:
                        status = max(status, 1)
                        log("remote_capture_failed", key=key, returncode=returncode)
                        first = exit3["first_failure"] if exit3.get("size") == size else time.time()
                        if time.time() - first >= 48 * 3600:
                            # Give up only after a failed attempt, so a long offline
                            # gap is never mistaken for 48 hours of failures.
                            state[key] = {"size": size}
                            _atomic_json(state_path, state)
                            log("remote_capture_gave_up", key=key, size=size, reason="exit3_48h")
                            print(f"{key}: gave up after 48 hours of exit-3 failures ({size} bytes)")
                            continue
                        state[key] = {"size": value["size"], "exit3": {"size": size, "first_failure": first}}
                        _atomic_json(state_path, state)
                        continue
                    if returncode or (size > before and _offset(capture_state) == before):
                        status = max(status, 1)
                        failed = value.get("failed", {})
                        count = failed.get("count", 0) + 1 if failed.get("size") == size else 1
                        log("remote_capture_failed", key=key, returncode=returncode)
                        if count >= 3:
                            state[key] = {"size": size}
                            log("remote_capture_gave_up", key=key, size=size)
                            print(f"{key}: gave up after 3 failed digest attempts ({size} bytes)")
                        else:
                            state[key] = {"size": value["size"], "failed": {"size": size, "count": count}}
                        _atomic_json(state_path, state)
                        continue
                    state[key] = {"size": size}
                    _atomic_json(state_path, state)
                    captured += 1
                    log("remote_captured", key=key, size=size)
                if seed:
                    if not dry_run:
                        state[seeded_marker] = {"size": 0}
                        _atomic_json(state_path, state)
                    print(f"{host}: {'would seed' if dry_run else 'seeded'} {seeded} transcripts")
                log("remote_pull_done", host=host, captured=captured, skipped_idle=skipped_idle,
                    unchanged=unchanged, skipped_headless=skipped_headless)
    return status
