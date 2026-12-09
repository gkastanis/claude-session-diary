"""SQLite evidence storage and canonical repository identity."""
from __future__ import annotations

import datetime as _dt
import os
import hashlib
import json
import sqlite3
import subprocess
import time
import sys
from pathlib import Path


def repo_key(cwd, timeout=2) -> dict | None:
    deadline = time.monotonic() + max(0, timeout)
    if timeout <= 0 or not cwd or not Path(cwd).is_dir():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--path-format=absolute",
             "--git-common-dir", "--show-toplevel"],
            capture_output=True, text=True, timeout=max(0.001, deadline - time.monotonic()))
        if proc.returncode:
            return None
        common, toplevel = proc.stdout.strip().splitlines()
        common = str(Path(common).resolve())
        if time.monotonic() >= deadline:
            return None
        origin = subprocess.run(["git", "-C", str(cwd), "config", "--get", "remote.origin.url"],
                                capture_output=True, text=True, timeout=max(0.001, deadline - time.monotonic()))
        url = origin.stdout.strip() if origin.returncode == 0 else ""
        main = Path(common).parent if Path(common).name == ".git" else Path(toplevel)
        return {"repo_key": common, "repo_name": main.name,
                "toplevel": str(main), "common_dir": common, "origin_url": url}
    except Exception:
        return None


def ledger_path() -> Path:
    if os.environ.get("SESSION_DIARY_LEDGER_DB"):
        return Path(os.environ["SESSION_DIARY_LEDGER_DB"])
    if os.environ.get("SESSION_DIARY_STATE_DIR"):
        return Path(os.environ["SESSION_DIARY_STATE_DIR"]) / "ledger.db"
    # Only import capture (and its dependencies) when no env var names the path.
    from capture import STATE_DIR
    return Path(STATE_DIR) / "ledger.db"


def open_ledger(path=None):
    path = Path(path) if path is not None else ledger_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Create privately before sqlite opens it, including its WAL sidecars.
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.fchmod(fd, 0o600)
    os.close(fd)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS repo (
                repo_key TEXT PRIMARY KEY, repo_name TEXT, toplevel TEXT, last_seen TEXT
            );
            CREATE TABLE IF NOT EXISTS session (
                session_id TEXT PRIMARY KEY, repo_key TEXT, repo_name TEXT, cwd TEXT,
                git_branch TEXT, entrypoint TEXT, first_ts TEXT, last_ts TEXT,
                transcript_path TEXT, archive_path TEXT, diary_ts TEXT
            );
            CREATE TABLE IF NOT EXISTS event (
                session_id TEXT NOT NULL, ts TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL,
                repo_key TEXT, cwd TEXT, branch TEXT, ref TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '', ok INTEGER,
                UNIQUE(session_id, ts, kind, ref, detail)
            );
            CREATE INDEX IF NOT EXISTS event_repo_branch ON event(repo_key, branch, ts);
            CREATE INDEX IF NOT EXISTS event_kind_ref ON event(kind, ref, ts);
            CREATE UNIQUE INDEX IF NOT EXISTS file_edit_session_path
                ON event(session_id, ref) WHERE kind='file_edit';
            CREATE TABLE IF NOT EXISTS signature (
                sig_id TEXT PRIMARY KEY, text TEXT, category TEXT,
                first_ts TEXT, last_ts TEXT, muted INTEGER DEFAULT 0, note TEXT
            );
            CREATE TABLE IF NOT EXISTS recovery (
                sig_id TEXT, session_id TEXT, ts TEXT, tool TEXT, command TEXT,
                UNIQUE(sig_id, session_id, ts)
            );
            CREATE INDEX IF NOT EXISTS recovery_sig_ts ON recovery(sig_id, ts);
            CREATE TABLE IF NOT EXISTS friction_schema (version INTEGER NOT NULL, rebuild INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS friction_annotation (
                old_id TEXT PRIMARY KEY, prefix TEXT, note TEXT, muted INTEGER
            );
            CREATE TABLE IF NOT EXISTS friction_rebuild_annotation (
                old_id TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS radar_cache (
                repo_key TEXT, item_id TEXT, kind TEXT, branch TEXT, worktree TEXT,
                text TEXT, last_ts TEXT, session_id TEXT, fingerprint TEXT, checked_at TEXT,
                PRIMARY KEY (repo_key, item_id)
            );
            CREATE TABLE IF NOT EXISTS dismissal (
                item_id TEXT PRIMARY KEY, repo_key TEXT, kind TEXT, ref TEXT,
                git_fingerprint TEXT NOT NULL, ts TEXT
            );
        """)
        if "command" not in {r[1] for r in conn.execute("PRAGMA table_info(event)")}:
            conn.execute("ALTER TABLE event ADD COLUMN command TEXT NOT NULL DEFAULT ''")
        if "note" not in {r[1] for r in conn.execute("PRAGMA table_info(signature)")}:
            conn.execute("ALTER TABLE signature ADD COLUMN note TEXT")
        if "unattached" not in {r[1] for r in conn.execute("PRAGMA table_info(friction_schema)")}:
            conn.execute("ALTER TABLE friction_schema ADD COLUMN unattached INTEGER NOT NULL DEFAULT 0")
        schema = conn.execute('SELECT version FROM friction_schema').fetchone()
        if schema is None or schema[0] < 3:
            legacy = schema is not None or conn.execute("SELECT 1 FROM signature LIMIT 1").fetchone() is not None or conn.execute(
                "SELECT 1 FROM event WHERE kind='tool_error' LIMIT 1").fetchone() is not None
            if legacy:
                from extract import redact_text
                # Version 2 already normalized other errors correctly. Only
                # its guard-category classifier IDs need re-extraction.
                selective = schema is not None and schema[0] == 2
                affected = ("category='guard' AND (instr(text, 'auto mode classifier') > 0 "
                            "OR instr(text, 'built-in Claude Code safety check') > 0) "
                            "AND NOT (instr(text, 'PreToolUse') > 0 AND "
                            "(instr(text, 'hook error') > 0 OR instr(text, 'BLOCKED') > 0)) "
                            "AND text NOT LIKE 'This session is isolated in the worktree%'"
                            if selective else "1")
                for row in conn.execute(f"SELECT * FROM signature WHERE ({affected}) AND (coalesce(note, '') != '' OR muted != 0)").fetchall():
                    prefix = redact_text(row["text"] or "", limit=None)[:140]
                    added = conn.execute("INSERT OR IGNORE INTO friction_annotation VALUES (?, ?, ?, ?)",
                                         (row["sig_id"], prefix, row["note"], row["muted"]))
                    if added.rowcount:
                        conn.execute("INSERT OR IGNORE INTO friction_rebuild_annotation VALUES (?)", (row["sig_id"],))
                    if not selective:
                        conn.execute("UPDATE signature SET text=? WHERE sig_id=?", (prefix, row["sig_id"]))
                targets = f"SELECT sig_id FROM signature WHERE {affected}"
                if selective:
                    conn.execute(f"DELETE FROM event WHERE kind='tool_error' AND ref IN ({targets})")
                    conn.execute(f"DELETE FROM recovery WHERE sig_id IN ({targets})")
                else:
                    conn.execute("DELETE FROM event WHERE kind='tool_error'")
                    conn.execute("DELETE FROM recovery")
                conn.execute(f"DELETE FROM signature WHERE ({affected}) AND coalesce(note, '') = '' AND coalesce(muted, 0)=0")
                print("Diary friction schema upgraded: run diary backfill to rebuild friction data.", file=sys.stderr)
            if schema is None:
                conn.execute("INSERT INTO friction_schema (version, rebuild) VALUES (3, ?)", (int(legacy),))
            else:
                conn.execute('UPDATE friction_schema SET version=3, rebuild=max(rebuild, ?)', (int(legacy),))
        columns = {r[1] for r in conn.execute("PRAGMA table_info(repo)")}
        for column in ("common_dir", "origin_url", "radar_checked_at"):
            if column not in columns:
                conn.execute(f"ALTER TABLE repo ADD COLUMN {column} TEXT")
        # Consolidate slice-1 identities written before origin was separated.
        for row in conn.execute("SELECT * FROM repo").fetchall():
            old = row["repo_key"]
            common = row["common_dir"] or old.split("|", 1)[0]
            origin = row["origin_url"] or (old.split("|", 1)[1] if "|" in old else "")
            if old != common:
                conn.execute("""INSERT OR IGNORE INTO repo
                    (repo_key, repo_name, toplevel, last_seen, common_dir, origin_url)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (common, row["repo_name"], row["toplevel"], row["last_seen"], common, origin))
                for dismissal in conn.execute("SELECT * FROM dismissal WHERE repo_key=?", (old,)).fetchall():
                    identity = f"{common}|{dismissal['kind']}|{dismissal['ref']}"
                    if dismissal["kind"] == "uncommitted" and Path(row["toplevel"]) != Path(common).parent:
                        identity += "|" + row["toplevel"]
                    new_id = hashlib.sha1(identity.encode()).hexdigest()[:8]
                    conn.execute("INSERT OR IGNORE INTO dismissal VALUES (?, ?, ?, ?, ?, ?)",
                                 (new_id, common, dismissal["kind"], dismissal["ref"],
                                  dismissal["git_fingerprint"], dismissal["ts"]))
                    conn.execute("DELETE FROM dismissal WHERE item_id=?", (dismissal["item_id"],))
                for table in ("session", "event"):
                    conn.execute(f"UPDATE {table} SET repo_key=? WHERE repo_key=?", (common, old))
                conn.execute("DELETE FROM repo WHERE repo_key=?", (old,))
            conn.execute("UPDATE repo SET common_dir=?, origin_url=? WHERE repo_key=?",
                         (common, origin, common))
        conn.commit()
        return conn
    except Exception:
        conn.close()
        raise


def _remember_repo(conn, identity, ts):
    if identity:
        conn.execute("""INSERT INTO repo
            (repo_key, repo_name, toplevel, last_seen, common_dir, origin_url)
            VALUES (:repo_key, :repo_name, :toplevel, :ts, :common_dir, :origin_url)
            ON CONFLICT(repo_key) DO UPDATE SET repo_name=excluded.repo_name,
            toplevel=excluded.toplevel, common_dir=excluded.common_dir,
            origin_url=excluded.origin_url, last_seen=max(repo.last_seen, excluded.last_seen)
        """, {**identity, "ts": ts or ""})


def upsert_session(conn, session):
    columns = ("session_id", "repo_key", "repo_name", "cwd", "git_branch", "entrypoint",
               "first_ts", "last_ts", "transcript_path", "archive_path", "diary_ts")
    data = {key: session.get(key) or None for key in columns}
    conn.execute("""INSERT INTO session VALUES (
        :session_id, :repo_key, :repo_name, :cwd, :git_branch, :entrypoint,
        :first_ts, :last_ts, :transcript_path, :archive_path, :diary_ts)
        ON CONFLICT(session_id) DO UPDATE SET
        repo_key=coalesce(excluded.repo_key, session.repo_key),
        repo_name=coalesce(excluded.repo_name, session.repo_name),
        cwd=coalesce(excluded.cwd, session.cwd),
        git_branch=coalesce(excluded.git_branch, session.git_branch),
        entrypoint=coalesce(excluded.entrypoint, session.entrypoint),
        first_ts=coalesce(min(session.first_ts, excluded.first_ts), session.first_ts, excluded.first_ts),
        last_ts=coalesce(max(session.last_ts, excluded.last_ts), session.last_ts, excluded.last_ts),
        transcript_path=coalesce(excluded.transcript_path, session.transcript_path),
        archive_path=coalesce(excluded.archive_path, session.archive_path),
        diary_ts=coalesce(excluded.diary_ts, session.diary_ts)
    """, data)


def resolve_events(events):
    return [(event, None if os.environ.get("SESSION_DIARY_HOST") else repo_key(event.get("cwd")))
            for event in events]


def add_events(conn, session_id, events, *, resolved=None):
    prepared = resolve_events(events) if resolved is None else resolved
    for event, identity in prepared:
        _remember_repo(conn, identity, event.get("ts"))
        conn.execute("""INSERT OR IGNORE INTO event
            (session_id, ts, kind, repo_key, cwd, branch, ref, detail, ok, command) VALUES (
            :session_id, :ts, :kind, :repo_key, :cwd, :branch, :ref, :detail, :ok, :command)
        """, {"session_id": session_id, "ts": event.get("ts") or "",
              "kind": event["kind"], "repo_key": identity["repo_key"] if identity else None,
              "cwd": event.get("cwd"), "branch": event.get("branch"),
              "ref": event.get("ref") or "", "detail": (event.get("detail") or "")[:300],
              "ok": event.get("ok"), "command": (event.get("command") or "")[:200]})
        if event["kind"] == "tool_error":
            conn.execute("""INSERT INTO signature (sig_id, text, category, first_ts, last_ts)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(sig_id) DO UPDATE SET
                text=CASE WHEN excluded.last_ts >= signature.last_ts THEN excluded.text ELSE signature.text END,
                category=CASE WHEN excluded.last_ts >= signature.last_ts THEN excluded.category ELSE signature.category END,
                first_ts=min(signature.first_ts, excluded.first_ts),
                last_ts=max(signature.last_ts, excluded.last_ts)""",
                (event["ref"], event["sig_text"], event["category"],
                 event.get("ts") or "", event.get("ts") or ""))
            recovery = event.get("recovery")
            if recovery:
                conn.execute("INSERT OR IGNORE INTO recovery VALUES (?, ?, ?, ?, ?)",
                             (event["ref"], session_id, recovery["ts"], recovery["tool"],
                              recovery["command"][:200]))


def ingest(conn, extracted, transcript_path, archive_path=None, *, remote=False):
    session = dict(extracted["session"])
    session["session_id"] = Path(transcript_path).name.removesuffix(".gz").removesuffix(".jsonl")
    from remote import mirror_root
    previous = conn.execute("SELECT transcript_path FROM session WHERE session_id=?",
                            (session["session_id"],)).fetchone()
    mirrored = bool(previous and previous[0] and
                    Path(previous[0]).expanduser().resolve().is_relative_to(mirror_root().resolve()))
    remote = remote or mirrored
    identity = None if remote else repo_key(session.get("cwd"))
    if identity:
        session.update({key: identity[key] for key in ("repo_key", "repo_name")})
    session.update(transcript_path=previous[0] if mirrored else str(transcript_path),
                   archive_path=str(archive_path) if archive_path else None)
    resolved = ([(event, None) for event in extracted["events"]] if remote
                else resolve_events(extracted["events"]))
    with conn:
        _remember_repo(conn, identity, session.get("last_ts"))
        upsert_session(conn, session)
        add_events(conn, session["session_id"], extracted["events"], resolved=resolved)
        if remote:
            conn.execute("UPDATE session SET repo_key=NULL, repo_name=NULL WHERE session_id=?", (session["session_id"],))
            conn.execute("UPDATE event SET repo_key=NULL WHERE session_id=?", (session["session_id"],))
    return {i["repo_key"] for i in [identity, *(i for _, i in resolved)] if i}


def repos(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM repo ORDER BY repo_name, repo_key")]


def evidence_branches(conn, key, kind):
    return {row[0] for row in conn.execute(
        "SELECT DISTINCT branch FROM event WHERE repo_key=? AND kind=? AND ok=1 AND branch != ''",
        (key, kind))}


def last_session(conn, repo_key, branch=None):
    if branch:
        row = conn.execute("""SELECT session_id, ts AS last_ts FROM event
            WHERE repo_key=? AND branch=? ORDER BY ts DESC, rowid DESC LIMIT 1
        """, (repo_key, branch)).fetchone()
        session = conn.execute("""SELECT session_id, last_ts FROM session
            WHERE repo_key=? AND git_branch=? ORDER BY last_ts DESC LIMIT 1
        """, (repo_key, branch)).fetchone()
        candidates = [dict(r) for r in (row, session) if r]
        if candidates:
            return max(candidates, key=lambda r: r["last_ts"] or "")
    row = conn.execute("""SELECT session_id, last_ts FROM (
        SELECT session_id, last_ts FROM session WHERE repo_key=?
        UNION ALL SELECT session_id, ts AS last_ts FROM event WHERE repo_key=?
        ) ORDER BY last_ts DESC LIMIT 1""", (repo_key, repo_key)).fetchone()
    return dict(row) if row else {}


def dismiss(conn, item_id, fingerprint, *, repo_key=None, kind=None, ref=None):
    with conn:
        conn.execute("INSERT OR REPLACE INTO dismissal VALUES (?, ?, ?, ?, ?, ?)",
                     (item_id, repo_key, kind, ref, fingerprint, _dt.datetime.now().isoformat()))


def is_dismissed(conn, item_id, fingerprint):
    return conn.execute("SELECT 1 FROM dismissal WHERE item_id=? AND git_fingerprint=?",
                        (item_id, fingerprint)).fetchone() is not None


def counts(conn):
    return {"sessions": conn.execute("SELECT count(*) FROM session").fetchone()[0],
            "events": dict(conn.execute("SELECT kind, count(*) FROM event GROUP BY kind")),
            "repos": conn.execute("SELECT count(*) FROM repo").fetchone()[0]}



def _best_recovery(conn, sig_id, exclude_session=None):
    row = conn.execute("""SELECT * FROM recovery WHERE sig_id=?
        AND (? IS NULL OR session_id != ?) ORDER BY ts DESC, session_id DESC LIMIT 1""",
        (sig_id, exclude_session, exclude_session)).fetchone()
    return _safe_recovery(row) if row else None


def file_command(command, tool="File"):
    """Render legacy JSON inputs without exposing their other fields."""
    if command.lstrip().startswith("{"):
        try:
            inp = json.loads(command)
            path = inp.get("file_path", "") if isinstance(inp, dict) else ""
            return f"{tool} {path if isinstance(path, str) else ''}".rstrip()
        except ValueError:
            return tool
    return command


def _safe_recovery(row):
    item = dict(row)
    if item["tool"] != "Bash":
        item["command"] = file_command(item["command"], item["tool"])
    return item


def friction(conn, days=30, category=None, repo_key=None, noted=False):
    cutoff = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)).isoformat() if days is not None else None
    rows = conn.execute("""SELECT s.sig_id, s.text, s.category, s.muted, s.note,
        count(DISTINCT e.session_id) AS sessions, count(*) AS count, max(e.ts) AS last_ts,
        (SELECT detail FROM event WHERE kind='tool_error' AND ref=s.sig_id
         ORDER BY ts DESC, rowid DESC LIMIT 1) AS detail
        FROM signature s JOIN event e ON e.ref=s.sig_id AND e.kind='tool_error'
        WHERE (? IS NULL OR julianday(e.ts) >= julianday(?))
        AND (? IS NULL OR s.category=?) AND (? IS NULL OR e.repo_key=?)
        AND (?=0 OR coalesce(s.note, '') != '')
        GROUP BY s.sig_id ORDER BY sessions DESC, last_ts DESC, s.sig_id""",
        (cutoff, cutoff, category, category, repo_key, repo_key, noted))
    items = [dict(row) for row in rows]
    for item in items:
        item["recovery"] = _best_recovery(conn, item["sig_id"])
    return items


def friction_detail(conn, sig_id):
    row = conn.execute("SELECT * FROM signature WHERE sig_id=?", (sig_id,)).fetchone()
    if row is None:
        return None
    return {**dict(row), "occurrences": [dict(r) for r in conn.execute(
        "SELECT * FROM event WHERE kind='tool_error' AND ref=? ORDER BY ts DESC, rowid DESC", (sig_id,))],
        "recoveries": [_safe_recovery(r) for r in conn.execute(
            "SELECT * FROM recovery WHERE sig_id=? ORDER BY ts DESC", (sig_id,))]}


def set_muted(conn, sig_id, muted):
    with conn:
        return conn.execute("UPDATE signature SET muted=? WHERE sig_id=?", (int(muted), sig_id)).rowcount > 0


def hint_for(conn, sig_id, exclude_session):
    row = conn.execute("""SELECT s.*, count(DISTINCT e.session_id) AS sessions
        FROM signature s JOIN event e ON e.ref=s.sig_id AND e.kind='tool_error'
        WHERE s.sig_id=? AND s.muted=0 AND s.category NOT IN ('user_reject', 'classifier') AND e.session_id != ?
        AND coalesce(s.note, '') != ''
        GROUP BY s.sig_id HAVING count(DISTINCT e.session_id) >= 2""",
        (sig_id, exclude_session)).fetchone()
    if row is None:
        return None
    return dict(row)


def set_note(conn, sig_id, note):
    if note is not None and (not note.strip() or len(note) > 300):
        raise ValueError("note must contain 1 to 300 characters")
    with conn:
        return conn.execute("UPDATE signature SET note=? WHERE sig_id=?", (note, sig_id)).rowcount > 0


def finish_friction_rebuild(conn):
    """Reattach legacy annotations only after a complete, successful backfill."""
    from extract import error_signature
    if not conn.execute("SELECT rebuild FROM friction_schema").fetchone()[0]:
        return
    with conn:
        for old in conn.execute("SELECT * FROM friction_annotation").fetchall():
            signature = error_signature(old['prefix'], None)
            guarded = signature and signature['category'] == 'guard'
            if not guarded and ('auto mode classifier' in old['prefix']
                                or 'built-in Claude Code safety check' in old['prefix']):
                continue
            matches = conn.execute("""SELECT s.sig_id FROM signature s
                WHERE substr(s.text, 1, length(?))=? AND EXISTS (
                    SELECT 1 FROM event e WHERE e.kind='tool_error' AND e.ref=s.sig_id)
                """, (old["prefix"], old["prefix"])).fetchall()
            exact = [match for match in matches if match[0] == old['old_id']]
            if exact:
                matches = exact
            if len(matches) != 1:
                continue
            new_id = matches[0][0]
            current = conn.execute("SELECT note FROM signature WHERE sig_id=?", (new_id,)).fetchone()[0]
            if current and old["note"] and current != old["note"]:
                # A new user annotation must not erase a retained legacy note.
                continue
            conn.execute("""UPDATE signature SET note=coalesce(note, ?), muted=max(muted, ?)
                WHERE sig_id=?""", (old["note"], old["muted"], new_id))
            conn.execute("DELETE FROM friction_annotation WHERE old_id=?", (old["old_id"],))
            if old["old_id"] != new_id:
                conn.execute("DELETE FROM signature WHERE sig_id=? AND NOT EXISTS (SELECT 1 FROM event WHERE kind='tool_error' AND ref=?)",
                             (old["old_id"], old["old_id"]))
        conn.execute("""UPDATE friction_schema SET rebuild=0, unattached=(
            SELECT count(*) FROM friction_rebuild_annotation r
            JOIN friction_annotation a ON a.old_id=r.old_id)""")
        conn.execute("DELETE FROM friction_rebuild_annotation")
