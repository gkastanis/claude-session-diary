"""Pull idle remote transcripts through the normal synchronous capture pipeline."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext

from state_paths import state_dir as resolve_state_dir


CAPTURE_SCRIPT = Path(__file__).resolve().with_name("capture.py")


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
    entrypoints = set()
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
            if isinstance(item.get("entrypoint"), str):
                entrypoints.add(item["entrypoint"])
            if isinstance(item.get("timestamp"), str):
                timestamp = item["timestamp"]
    # `claude -p` runs (scripts, scheduled briefings) record entrypoint "sdk-cli";
    # one later resumed interactively also has "cli" lines and is kept.
    return cwd if cwd is not None else "", timestamp, entrypoints == {"sdk-cli"}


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
    # Earlier pulls stored just the completed byte count.
    return {key: {"size": value} if isinstance(value, int) else value
            for key, value in values.items()}


def pull(hosts=None, *, seed=False, all=False, idle_minutes=30, dry_run=False,
         runner=subprocess.run, capture_script=None):
    hosts = list(dict.fromkeys(hosts or os.environ.get("SESSION_DIARY_REMOTES", "").split()))
    if not hosts:
        print("No remote hosts configured.")
        return 0
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", h) for h in hosts):
        raise ValueError("Remote hosts must be SSH host aliases without paths or options")
    root = Path(os.environ.get("SESSION_DIARY_REMOTE_DIR",
                               "~/.local/share/claude-session-diary/remote")).expanduser()
    state_dir = resolve_state_dir()
    pull_dir = state_dir / "remote-pull"
    if not dry_run:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        pull_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        pull_dir.chmod(0o700)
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
            state = _load_pull_state(source)
            if not dry_run and source != state_path and source.exists():
                _atomic_json(state_path, state)
                # Keep the old file out of the lookup path once migrated.
                source.rename(source.with_name(source.name + ".migrated"))
            log("remote_pull_start", hosts=hosts)
            status = 0
            for host in hosts:
                destination = root / host
                if root.is_symlink() or destination.is_symlink():
                    continue
                destination.mkdir(mode=0o700, parents=True, exist_ok=True)
                argv = ["rsync", "-a", "--no-links", "--timeout=60", "-e",
                        "ssh -o BatchMode=yes -o ConnectTimeout=10",
                        "--include=/*/", "--include=/*/*.jsonl", "--exclude=*",
                        f"{host}:.claude/projects/", str(destination) + "/"]
                try:
                    result = runner(argv, capture_output=True, text=True)
                    returncode, stderr = result.returncode, result.stderr or ""
                except OSError as exc:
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
                seeded_marker = f"{host}/.seeded"  # stems never contain a dot
                if not seed and not all and seeded_marker not in state and not any(
                        key.startswith(host + "/") for key in state):
                    print(f"{host}: not seeded yet; run diary pull --host {host} --seed first (or --all to digest everything)")
                    log("remote_pull_unseeded", host=host)
                    status = 2
                    continue
                captured = skipped_idle = unchanged = seeded = skipped_headless = 0
                cutoff = time.time() - idle_minutes * 60
                paths = []
                for project in destination.iterdir():
                    if project.is_symlink() or not project.is_dir():
                        continue
                    for path in project.glob("*.jsonl"):
                        if path.is_symlink() or not path.is_file():
                            continue
                        if not re.fullmatch(r"[A-Za-z0-9_-]+", path.stem):
                            log("remote_skipped_name", host=host, name=path.name)
                            continue
                        paths.append((path, path.stat()))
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
                    if stat.st_mtime > cutoff:
                        skipped_idle += 1
                        continue
                    value = state.get(key, {"size": 0})
                    if size <= value["size"]:
                        unchanged += 1
                        continue
                    if dry_run:
                        print(f"Would capture {key} ({size} bytes): {path}")
                        continue
                    cwd, timestamp, headless = transcript_context(path)
                    if headless:
                        # Automated runs are not sessions to remember, and a digest
                        # of one tends to follow its prompt instead of summarising.
                        state[key] = {"size": size}
                        _atomic_json(state_path, state)
                        skipped_headless += 1
                        log("remote_skipped_headless", key=key, size=size)
                        continue
                    event = {"session_id": path.stem, "transcript_path": str(path),
                             "cwd": cwd, "hook_event_name": "SessionEnd"}
                    env = dict(os.environ, SESSION_DIARY_HOST=host,
                               SESSION_DIARY_STATE_DIR=str(state_dir), SESSION_DIARY_STRICT_EXIT="1")
                    env.pop("SESSION_DIARY_ENTRY_TS", None)
                    if timestamp is not None:
                        env["SESSION_DIARY_ENTRY_TS"] = timestamp
                    logfile = os.environ.get("SESSION_DIARY_LOG")
                    before = _offset(capture_state)
                    try:
                        output = open(logfile, "a", encoding="utf-8") if logfile else nullcontext(None)
                        with output as stream:
                            result = subprocess.run(
                                [sys.executable, str(capture_script or CAPTURE_SCRIPT)],
                                input=json.dumps(event), text=True, env=env,
                                stdout=stream, stderr=stream, timeout=900)
                        returncode = result.returncode
                    except (subprocess.TimeoutExpired, OSError):
                        returncode = -1
                    if returncode == 3:
                        # The digest itself failed (model, auth, usage limit): always retry.
                        status = max(status, 1)
                        log("remote_capture_failed", key=key, returncode=returncode)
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
