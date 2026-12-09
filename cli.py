#!/usr/bin/env python3
"""Local ledger and radar commands."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import shutil
import sys
from contextlib import closing
from pathlib import Path

from archive import archive, archive_dir
from extract import extract
import ledger
import radar


def backfill(conn, projects, archives, *, host=None):
    # Match only direct children of each project, excluding subagent trees.
    paths = {p.name.removesuffix(".jsonl.gz"): (p, False)
             for p in sorted(archives.glob("*/*.jsonl.gz")) if p.is_file()}
    paths.update({p.stem: (p, bool(host)) for p in sorted(projects.glob("*/*.jsonl")) if p.is_file()})
    errors = 0
    for session_id, (path, remote) in paths.items():
        try:
            extracted = extract(path)
            extracted["session"].setdefault("session_id", session_id)
            archived = path if path.suffix == ".gz" else archive(path, session_id)
            if archived is None:
                errors += 1
            ledger.ingest(conn, extracted, path, archived, remote=remote)
        except Exception:
            errors += 1
    if not errors:
        ledger.finish_friction_rebuild(conn)
    radar.refresh_cache(conn)
    return {**ledger.counts(conn), "errors": errors}


def recent_items(items, days):
    import datetime as dt
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    def recent(item):
        try:
            stamp = dt.datetime.fromisoformat(item["last_ts"].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.astimezone()
            return stamp >= cutoff
        except (ValueError, TypeError):
            return False
    visible = [i for i in items if recent(i)]
    return visible, len(items) - len(visible)



def selected_repo(conn, value, parser):
    """Existing paths win; bare, nonexistent paths are ledger repo names."""
    value = str(value)
    if not Path(value).exists() and '/' not in value:
        matches = conn.execute('SELECT repo_key, toplevel FROM repo WHERE repo_name=? ORDER BY toplevel',
                               (value,)).fetchall()
        if not matches:
            parser.error('no known repo named ' + value)
        if len(matches) > 1:
            parser.error('several repos named ' + value + ': ' + ', '.join(r['toplevel'] for r in matches))
        return matches[0]['repo_key']
    identity = ledger.repo_key(value)
    return identity['repo_key'] if identity else None


def friction_command(conn, args, parser):
    action = args.friction_action
    if action and action != "export":
        item = ledger.friction_detail(conn, args.sig)
        if item is None:
            parser.error("unknown friction signature: " + args.sig)
        if action == "note":
            try:
                ledger.set_note(conn, args.sig, None if args.clear else args.text)
            except ValueError as exc:
                parser.error(str(exc))
            print(f"{args.sig}: note {'cleared' if args.clear else 'set'}")
        elif action in ("mute", "unmute"):
            ledger.set_muted(conn, args.sig, action == "mute")
            print(f"{args.sig}: {'muted' if action == 'mute' else 'unmuted'}")
        else:
            print(f"{args.sig}  {item['category']}  {item['text']}" + ("  (muted)" if item["muted"] else ""))
            if item["note"]:
                print("note: " + item["note"])
            for occurrence in item["occurrences"]:
                print(f"{occurrence['ts']}  session {occurrence['session_id']}  {occurrence['detail']}")
                if occurrence["command"]:
                    print("    failed: " + ledger.file_command(occurrence["command"]))
            if not item["note"]:
                for recovery in item["recoveries"]:
                    print(f"{recovery['ts']}  session {recovery['session_id']}  next similar success: {recovery['command']}")
        return 0
    key = None
    if args.repo is not None:
        key = selected_repo(conn, args.repo, parser)
        if key is None:
            return 0
    items = ledger.friction(conn, days=None if args.all else args.days,
                            category=args.category, repo_key=key, noted=args.noted)
    if action == "export":
        for item in items:
            print(json.dumps({k: item[k] for k in
                              ("sig_id", "category", "sessions", "count", "text", "note")}))
        return 0
    width = min(110, shutil.get_terminal_size((110, 24)).columns)
    def shortened(line):
        if len(line) <= width:
            return line
        prefix = line[:max(0, width - 3)]
        if len(prefix) < len(line) and not line[len(prefix)].isspace():
            # Back up to a word boundary unless that would drop most of the line.
            cut = prefix.rsplit(" ", 1)[0] if " " in prefix else ""
            if len(cut) >= len(prefix) * 0.6:
                prefix = cut
        return prefix.rstrip() + "..."
    print(shortened("sig       sessions  count  last              category     note  error"))
    for item in items:
        stamp = item["last_ts"][:16].replace("T", " ")
        line = (f"{item['sig_id']}  {item['sessions']:8}  {item['count']:5}  "
                f"{stamp:16}  {item['category']:11}  {'*' if item['note'] else '':4}  {item['text']}")
        print(shortened(line))
        if item["note"]:
            print(shortened("          note: " + item["note"]))
        elif item["recovery"]:
            recovery = item["recovery"]
            print(shortened(f"          next similar success: {recovery['command']}   (session {recovery['session_id'][:8]})"))
    return 0

def main(argv=None):
    parser = argparse.ArgumentParser(prog="diary")
    sub = parser.add_subparsers(dest="command", required=True)
    pull = sub.add_parser("pull")
    pull.add_argument("--host", action="append")
    pull.add_argument("--seed", action="store_true")
    pull.add_argument("--all", action="store_true", help="Digest unseeded hosts too")
    pull.add_argument("--idle-minutes", type=float, default=30)
    pull.add_argument("--dry-run", action="store_true")
    view = sub.add_parser("radar")
    view.add_argument("--repo")
    view.add_argument("--json", action="store_true", help="print a stable JSON array")
    view.add_argument("--all", action="store_true", help="include older items")
    view.add_argument("--days", type=int, default=30)
    friction = sub.add_parser("friction")
    friction.add_argument("--repo")
    friction.add_argument("--all", action="store_true", help="include older occurrences")
    friction.add_argument("--days", type=int, default=30)
    friction.add_argument("--category", choices=("guard", "classifier", "harness", "user_reject", "cli", "other"))
    friction.add_argument("--noted", action="store_true", help="only signatures with notes")
    actions = friction.add_subparsers(dest="friction_action")
    for action in ("show", "mute", "unmute"):
        actions.add_parser(action).add_argument("sig")
    note = actions.add_parser("note")
    note.add_argument("sig")
    content = note.add_mutually_exclusive_group(required=True)
    content.add_argument("text", nargs="?")
    content.add_argument("--clear", action="store_true")
    actions.add_parser("export")
    hide = sub.add_parser("dismiss")
    hide.add_argument("id")
    fill = sub.add_parser("backfill")
    fill.add_argument("--projects", type=Path, default=Path.home() / ".claude/projects")
    fill.add_argument("--archive", type=Path, default=archive_dir())
    fill.add_argument("--host", help="sessions came from this pulled machine: never link them to local repos")
    args = parser.parse_args(argv)
    if args.command == "pull":
        import remote
        return remote.pull(args.host, seed=args.seed, all=args.all,
                           idle_minutes=args.idle_minutes, dry_run=args.dry_run)
    if os.environ.get("SESSION_DIARY_LEDGER", "1") == "0":
        return 0
    if args.command == "backfill":
        # The override is both an archive source and the destination for live files.
        os.environ["SESSION_DIARY_ARCHIVE_DIR"] = str(args.archive)
    try:
        with closing(ledger.open_ledger()) as conn:
            if args.command == "friction" and conn.execute("SELECT rebuild FROM friction_schema").fetchone()[0]:
                print("Diary friction data needs rebuilding: run diary backfill.", file=sys.stderr)
            if args.command == "friction":
                pending = conn.execute('SELECT unattached FROM friction_schema').fetchone()[0]
                rebuilding = conn.execute('SELECT rebuild FROM friction_schema').fetchone()[0]
                if pending and not rebuilding:
                    print(f'Diary friction: {pending} annotations could not be reattached after backfill.', file=sys.stderr)
                    with conn:
                        conn.execute('UPDATE friction_schema SET unattached=0')
                return friction_command(conn, args, parser)
            if args.command == "backfill":
                print(json.dumps(backfill(conn, args.projects, args.archive, host=args.host), sort_keys=True))
                return 0
            key = None
            if args.command == "radar" and args.repo is not None:
                key = selected_repo(conn, args.repo, parser)
                if key is None:
                    if args.json:
                        print('[]')
                    return 0
            items = (radar.loose_ends(conn) if args.command == "dismiss"
                     else radar.refresh_cache(conn, [key] if key else None))
            if args.command == "dismiss":
                item = next((item for item in items if item["id"] == args.id), None)
                if item is None:
                    item = next((dict(row) for row in conn.execute(
                        "SELECT *, item_id AS id FROM radar_cache WHERE item_id=?", (args.id,))), None)
                if item is None:
                    checkout = radar.local_checkout(os.getcwd())
                    if checkout:
                        import time
                        live, _ = radar.cached_context_items(conn, checkout, time.monotonic() + 2)
                        item = next((i for i in live if i["id"] == args.id), None)
                if item is None:
                    parser.error("no current radar item with that id")
                ledger.dismiss(conn, item["id"], item["fingerprint"],
                               repo_key=item["repo_key"], kind=item["kind"], ref=item["branch"])
            else:
                visible, hidden = recent_items(items, args.days) if not args.all else (items, 0)
                if args.json:
                    print(json.dumps(radar.json_items(visible), ensure_ascii=False))
                else:
                    for line in radar.format_lines(visible):
                        print(line)
                if hidden:
                    print(f"{hidden} more older than {args.days} days (diary radar --all)",
                          file=sys.stderr if args.json else sys.stdout)
    except BrokenPipeError:
        raise
    except (OSError, sqlite3.Error) as exc:
        print(f"diary: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        # Output piped into head or similar; exit quietly.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
