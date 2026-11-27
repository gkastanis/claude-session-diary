#!/usr/bin/env python3
"""Local ledger and radar commands."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from archive import archive, archive_dir
from extract import extract
import ledger
import radar


def backfill(conn, projects, archives):
    # Match only direct children of each project, excluding subagent trees.
    paths = {p.name.removesuffix(".jsonl.gz"): p
             for p in sorted(archives.glob("*/*.jsonl.gz")) if p.is_file()}
    paths.update({p.stem: p for p in sorted(projects.glob("*/*.jsonl")) if p.is_file()})
    errors = 0
    for session_id, path in paths.items():
        try:
            extracted = extract(path)
            extracted["session"].setdefault("session_id", session_id)
            archived = path if path.suffix == ".gz" else archive(path, session_id)
            if archived is None:
                errors += 1
            ledger.ingest(conn, extracted, path, archived)
        except Exception:
            errors += 1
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


def main(argv=None):
    parser = argparse.ArgumentParser(prog="diary")
    sub = parser.add_subparsers(dest="command", required=True)
    view = sub.add_parser("radar")
    view.add_argument("--repo", type=Path)
    view.add_argument("--all", action="store_true", help="include older items")
    view.add_argument("--days", type=int, default=30)
    hide = sub.add_parser("dismiss")
    hide.add_argument("id")
    fill = sub.add_parser("backfill")
    fill.add_argument("--projects", type=Path, default=Path.home() / ".claude/projects")
    fill.add_argument("--archive", type=Path, default=archive_dir())
    args = parser.parse_args(argv)
    if os.environ.get("SESSION_DIARY_LEDGER", "1") == "0":
        return 0
    if args.command == "backfill":
        # The override is both an archive source and the destination for live files.
        os.environ["SESSION_DIARY_ARCHIVE_DIR"] = str(args.archive)
    try:
        with closing(ledger.open_ledger()) as conn:
            if args.command == "backfill":
                print(json.dumps(backfill(conn, args.projects, args.archive), sort_keys=True))
                return 0
            key = None
            if args.command == "radar" and args.repo is not None:
                identity = ledger.repo_key(str(args.repo))
                if identity is None:
                    return 0
                key = identity["repo_key"]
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
                for line in radar.format_lines(visible):
                    print(line)
                if hidden:
                    print(f"{hidden} more older than {args.days} days (diary radar --all)")
    except (OSError, sqlite3.Error) as exc:
        print(f"diary: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
