"""Time-bounded, local git checks over repositories seen in the ledger."""
from __future__ import annotations

import datetime as _dt
import hashlib
import re
import subprocess
import tempfile
import time
from pathlib import Path


import ledger

# Remote branches that are release lines, not work: 1.1.x, 11.x, main, master, ...
RELEASE_LINE = re.compile(r"^(?:\d+(?:\.\d+)*\.x|\d+\.x-\d+\.x|main|master|develop|trunk)$")


def _git(cwd, args, deadline):
    remaining = deadline - time.monotonic() if deadline is not None else 2
    if remaining <= 0:
        return None
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                                text=True, timeout=min(2, remaining))
        return result.stdout.rstrip("\n") if result.returncode == 0 else None
    except Exception:
        return None


def _temp_root():
    return Path(tempfile.gettempdir()).resolve()


def _short_path(path):
    path = Path(path)
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def _scan_repo(known, state, budget_s=None):
    deadline = time.monotonic() + max(0, budget_s) if budget_s is not None else None
    items = []
    complete = True

    def git(cwd, args):
        nonlocal complete
        result = _git(cwd, args, deadline)
        if result is None:
            complete = False
        return result

    def expired():
        return deadline is not None and time.monotonic() >= deadline

    try:
        for known in [known]:
            if expired():
                break
            common = Path(known["common_dir"])
            if common.is_relative_to(_temp_root()):
                continue
            if not common.is_dir():
                complete = False
                continue
            key = known["repo_key"]

            def refs(args):
                return git(common, ["--git-dir=" + str(common), *args])

            worktrees = refs(["worktree", "list", "--porcelain"])
            if worktrees is None:
                continue
            paths = [line[len("worktree "):] for line in worktrees.splitlines()
                     if line.startswith("worktree ")]
            live = [p for p in paths if Path(p).is_dir()]
            if not live:
                complete = False
                continue
            main = paths[0]
            seen = state["seen"]
            active = [p for p in live if any(Path(c).resolve().is_relative_to(Path(p).resolve()) for c in seen)]
            active = active or ([main] if main in live else [])

            def add(kind, branch, text, fingerprint, worktree=None):
                if fingerprint is None or expired():
                    return
                identity = f"{key}|{kind}|{branch}"
                if worktree and worktree != main:
                    identity += "|" + worktree
                item_id = hashlib.sha1(identity.encode()).hexdigest()[:8]
                if (item_id, fingerprint) in state["dismissed"]:
                    return
                last = state["last"].get(branch, state["last"][None])
                if worktree and worktree != main:
                    text += " (" + _short_path(worktree) + ")"
                items.append({"id": item_id, "repo_name": known["repo_name"], "repo_key": key,
                              "repo_path": main, "worktree": worktree,
                              "branch": branch, "kind": kind, "text": text,
                              "last_ts": last.get("last_ts") or "",
                              "session_id": last.get("session_id") or "",
                              "fingerprint": fingerprint})

            for cwd in active:
                status = git(cwd, ["--no-optional-locks", "status", "--porcelain",
                                   "--untracked-files=all"])
                if not status:
                    continue
                checkout = local_checkout(cwd)
                if checkout is None:
                    complete = False
                branch = checkout["branch"] if checkout else ""
                head = checkout["head"] if checkout else None
                if expired():
                    break
                # A missing symbolic ref with a valid HEAD is a detached checkout.
                branch = branch or ("(detached)" if head else "")
                text = status_text(status)
                fingerprint = (head or "unborn") + "|" + hashlib.sha1(status.encode()).hexdigest()
                add("uncommitted", branch, text, fingerprint, cwd)

            raw = refs(["for-each-ref",
                        "--format=%(refname:short)\t%(upstream:short)\t%(upstream:track)"
                        "\t%(upstream)\t%(committerdate:unix)\t%(worktreepath)", "refs/heads"])
            if raw is None:
                continue
            branches = {}
            touched = state["touched"]
            created = state["created"]
            mr_merged = state["mr_merged"]
            for line in raw.splitlines():
                # The worktree path comes last, so a tab inside it stays in that field.
                parts = line.split("\t", 5)
                parts += [""] * (6 - len(parts))
                branches[parts[0]] = parts[1:]
            default = refs(["for-each-ref", "--format=%(symref)", "refs/remotes/origin/HEAD"])
            default = (default or "").removeprefix("refs/remotes/")
            origin_head = default
            default = default or ("main" if "main" in branches else "master" if "master" in branches else "")
            main_branch = next((name for name, info in branches.items() if info[4] == main), "")

            def remote_upstream(name):
                info = branches.get(name)
                if info and info[1] != "[gone]" and info[2].startswith("refs/remotes/"):
                    return info[2].removeprefix("refs/remotes/")
                return ""

            remote_copies = {}

            def same_name_copies(name):
                """Remote-tracking refs with the branch's own name (pushed copies)."""
                if not remote_copies:
                    listed = refs(["for-each-ref", "--format=%(refname:short)", "refs/remotes"])
                    remote_copies[None] = listed is not None
                    for ref in (listed or "").splitlines():
                        remote_copies.setdefault(ref.partition("/")[2], []).append(ref)
                if not remote_copies[None]:
                    return None  # unknown: callers must not assume "never pushed"
                return remote_copies.get(name, [])

            def release_upstream(name):
                upstream = remote_upstream(name)
                return upstream if RELEASE_LINE.match(upstream.partition("/")[2]) else ""

            # Without origin/HEAD the local main/master fallback may be stale, so the
            # main checkout's upstream is also a base when it is a release line
            # (origin/1.1.x), never when it is work (origin/v2).
            release = "" if origin_head else release_upstream(main_branch)
            bases = list(dict.fromkeys(filter(None, (default, release))))

            def branch_bases(name):
                # A branch's upstream is a base only when it is another release line
                # (an issue branch tracking origin/1.1.x), never its own pushed copy.
                upstream = release_upstream(name)
                if upstream.partition("/")[2] == name:
                    upstream = ""
                return list(dict.fromkeys([*bases, *([upstream] if upstream else [])]))

            cherries = {}

            def has_new_patches(name):
                for base in branch_bases(name):
                    pair = (base, name)
                    if pair not in cherries:
                        cherry = refs(["cherry", base, name])
                        cherries[pair] = cherry is not None and any(
                            line.startswith("+") for line in cherry.splitlines())
                    if not cherries[pair]:
                        return False
                return True

            issue_commits = {}

            def issue_merged(name):
                """drupal.org squash: a later '#<nid> ...' commit on a base covering the branch."""
                nid, separator, _ = name.partition("-")
                if not (separator and len(nid) >= 6 and nid.isascii() and nid.isdecimal()):
                    return False
                # Sibling branches for one issue: a squash cannot say which one it covers.
                if sum(1 for other in branches if other.partition("-")[0] == nid) > 1:
                    return False
                info = branches[name]
                # Commits beyond the branch's own pushed copies cannot be in the squash,
                # unless the files they touch already match a base (pushed elsewhere).
                copies = same_name_copies(name)
                # Unknown remotes, or a recorded push whose copy is gone (deleted on
                # merge): later local commits cannot be told apart, keep the branch.
                if copies is None or (not copies and name in state.get("pushed", ())):
                    return False
                beyond_files = None
                if copies:
                    beyond = refs(["log", "--format=", "--name-only", "refs/heads/" + name, "--not", *copies])
                    if beyond is None:
                        return False
                    beyond_files = sorted(set(beyond.splitlines()) - {""})
                if not info[3].isdigit():
                    return False
                pattern = r"^([a-z]+(\([^)]*\))?!?: )?(Issue )?#" + nid + r"([^0-9]|$)"
                for base in branch_bases(name):
                    pair = (base, nid)
                    if pair not in issue_commits:
                        found = refs(["log", "-E", "--grep=" + pattern, "--format=%H %ct", "-n", "1", base])
                        sha, _, stamp = (found or "").partition(" ")
                        issue_commits[pair] = (sha, int(stamp)) if stamp.isdigit() else None
                    if issue_commits[pair] is None or issue_commits[pair][1] < int(info[3]):
                        continue
                    if beyond_files and refs(["diff", "--name-only", base, "refs/heads/" + name,
                                              "--", *beyond_files]) != "":
                        continue
                    # The squash must touch every file the branch changed.
                    changed = refs(["diff", "--name-only", f"{base}...refs/heads/{name}"])
                    squashed = refs(["show", "--name-only", "--format=", issue_commits[pair][0]])
                    if changed is not None and squashed is not None and changed.strip() and \
                            set(changed.splitlines()) <= set(squashed.splitlines()):
                        return True
                return False

            for name in sorted(touched & branches.keys()):
                if name in mr_merged or branches[name][1] == "[gone]":
                    continue
                count = refs(["rev-list", "--count", "refs/heads/" + name, "--not", "--remotes"])
                if (count is not None and count.isdigit() and int(count)
                        and (name == default.removeprefix("origin/") or has_new_patches(name))
                        and not issue_merged(name)):
                    sha = refs(["rev-parse", "refs/heads/" + name])
                    noun = "commit" if int(count) == 1 else "commits"
                    add("unpushed", name, f"{count} {noun} not pushed", sha)
            if expired():
                continue
            merged = {}

            def is_merged(name, candidates):
                for base in candidates:
                    if base not in merged:
                        result = refs(["branch", "--format=%(refname:short)", "--merged", base])
                        merged[base] = set(result.splitlines()) if result is not None else set()
                    if name in merged[base]:
                        return True
                return False

            default_name = default.removeprefix("origin/")
            for name in sorted(created & branches.keys()):
                candidates = branch_bases(name)
                if (not candidates or name == default_name or name in mr_merged
                        # The main checkout on the release line itself (1.1.x), or on a
                        # fork line never pushed under its own name (pb-main tracking pb/main).
                        or (release and name == main_branch
                            and (name == release.partition("/")[2] or same_name_copies(name) == []))
                        or branches[name][1] == "[gone]"):
                    continue
                if is_merged(name, candidates) or not has_new_patches(name) or issue_merged(name):
                    continue
                sha = refs(["rev-parse", "refs/heads/" + name])
                add("not_merged", name, f"branch {name} not merged", sha)
    except Exception:
        complete = False
    return ordered(items), complete and not expired()


def format_lines(items) -> list[str]:
    if not items:
        return []
    items = ordered(items)
    names = {}
    for item in items:
        names.setdefault(item["repo_name"], set()).add(item["repo_key"] if "repo_key" in item else item["repo_name"])
    labels = [_short_path(i.get("repo_path", i.get("repo_key", i["repo_name"])))
              if len(names[i["repo_name"]]) > 1 else i["repo_name"] for i in items]
    branches = [i["branch"] or "(detached)" for i in items]
    widths = [max(map(len, labels)), max(map(len, branches)), max(len(i["text"]) for i in items)]
    lines = []
    for item, label, branch in zip(items, labels, branches):
        try:
            stamp = _dt.datetime.fromisoformat(item["last_ts"].replace("Z", "+00:00"))
            stamp = stamp.astimezone().strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            stamp = "unknown"
        lines.append(f"{item['id']}  {label:<{widths[0]}}  "
                     f"{branch:<{widths[1]}}  {item['text']:<{widths[2]}}  "
                     f"last: {stamp}  session {item['session_id'][:8]}")
    return lines


def json_items(items):
    """Stable public radar fields, in the same order as the table."""
    now = _dt.datetime.now(_dt.timezone.utc)
    result = []
    for item in ordered(items):
        stamp = timestamp_key(item['last_ts'])
        age = None if stamp == _dt.datetime.min.replace(tzinfo=_dt.timezone.utc) else (now - stamp).days
        result.append({**{key: item[key] for key in (
            'id', 'repo_name', 'repo_path', 'branch', 'kind', 'text', 'last_ts', 'session_id')},
            'age_days': age})
    return result


def timestamp_key(value):
    try:
        stamp = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(_dt.timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return _dt.datetime.min.replace(tzinfo=_dt.timezone.utc)


def ordered(items):
    # Stable secondary order, then descending timestamp instants.
    return sorted(sorted(items, key=lambda i: (i.get("kind", ""), i["branch"],
                                               i.get("repo_key", ""), i.get("worktree") or "")),
                  key=lambda i: timestamp_key(i["last_ts"]), reverse=True)


def loose_ends(conn, repo=None, budget_s=None, *, with_completeness=False, repo_keys=None):
    from concurrent.futures import ThreadPoolExecutor
    known = [r for r in ledger.repos(conn)
             if (repo is None or r["repo_key"] == repo)
             and (repo_keys is None or r["repo_key"] in repo_keys)]
    states = []
    for r in known:
        key = r["repo_key"]
        sessions = [dict(s) for s in conn.execute("SELECT * FROM session WHERE repo_key=?", (key,))]
        events = [dict(e) for e in conn.execute("SELECT * FROM event WHERE repo_key=?", (key,))]
        branches = {e["branch"] for e in events} | {s["git_branch"] for s in sessions}
        states.append(dict(
            seen=[x["cwd"] for x in sessions + events if x["cwd"]],
            dismissed={(d[0], d[1]) for d in conn.execute(
                "SELECT item_id, git_fingerprint FROM dismissal")},
            last={b: ledger.last_session(conn, key, b) for b in branches | {None}},
            touched={s["git_branch"] for s in sessions if s["git_branch"]} |
                    {e["branch"] for e in events if e["ok"] and e["kind"] in
                     ("commit", "push", "branch_create", "checkout")} |
                    {e["ref"] for e in events if e["ok"] and e["kind"] in
                     ("push", "branch_create", "checkout")},
            created={e["branch"] for e in events if e["ok"] and e["kind"] == "branch_create"},
            mr_merged={e["branch"] for e in events if e["ok"] and e["kind"] == "mr_merge"},
            pushed={e["ref"] for e in events if e["ok"] and e["kind"] == "push"}))
    deadline = time.monotonic() + max(0, budget_s) if budget_s is not None else None
    def scan(pair):
        remaining = max(0, deadline - time.monotonic()) if deadline is not None else None
        return _scan_repo(*pair, budget_s=remaining)
    with ThreadPoolExecutor(max_workers=8) as pool:
        batches = list(pool.map(scan, zip(known, states)))
    items = ordered([item for batch, complete in batches for item in batch])
    complete_keys = {r["repo_key"] for r, (_, complete) in zip(known, batches) if complete}
    return (items, complete_keys) if with_completeness else items


def refresh_cache(conn, repo_keys=None):
    checked = _dt.datetime.now(_dt.timezone.utc).isoformat()
    keys = set(repo_keys) if repo_keys is not None else {r["repo_key"] for r in ledger.repos(conn)}
    items, complete = loose_ends(conn, with_completeness=True, repo_keys=keys)
    items = [i for i in items if i["repo_key"] in keys]
    store_cache(conn, keys & complete, items, checked)
    return items


def store_cache(conn, keys, items, checked=None):
    checked = checked or _dt.datetime.now(_dt.timezone.utc).isoformat()
    for key in sorted(keys):
        with conn:
            conn.execute("UPDATE repo SET radar_checked_at=radar_checked_at WHERE repo_key=?", (key,))
            row = conn.execute("SELECT radar_checked_at FROM repo WHERE repo_key=?", (key,)).fetchone()
            if row and timestamp_key(row[0]) > timestamp_key(checked):
                continue
            conn.execute("DELETE FROM radar_cache WHERE repo_key=?", (key,))
            conn.executemany("INSERT INTO radar_cache VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(key, i["id"], i["kind"], i["branch"], i["worktree"], i["text"],
                  i["last_ts"], i["session_id"], i["fingerprint"], checked)
                 for i in items if i["repo_key"] == key])
            conn.execute("UPDATE repo SET radar_checked_at=? WHERE repo_key=?", (checked, key))


def cached_items(conn, key):
    return [dict(r) for r in conn.execute("""SELECT c.*, c.item_id AS id,
        r.repo_name, r.toplevel AS repo_path FROM radar_cache c JOIN repo r USING(repo_key)
        WHERE c.repo_key=? AND NOT EXISTS (SELECT 1 FROM dismissal d
        WHERE d.item_id=c.item_id AND d.git_fingerprint=c.fingerprint)""", (key,))]


def local_checkout(cwd):
    """Resolve ordinary and linked worktrees from git metadata without git processes."""
    path = Path(cwd).resolve()
    for root in (path, *path.parents):
        dotgit = root / ".git"
        if dotgit.is_dir():
            gitdir = dotgit
        elif dotgit.is_file():
            value = dotgit.read_text().strip()
            if not value.startswith("gitdir: "):
                return None
            gitdir = (root / value[8:]).resolve()
        else:
            continue
        common_file = gitdir / "commondir"
        common = (gitdir / common_file.read_text().strip()).resolve() if common_file.is_file() else gitdir.resolve()
        head = (gitdir / "HEAD").read_text().strip()
        branch = "(detached)"
        if head.startswith("ref: "):
            ref = head[5:]
            branch = ref.removeprefix("refs/heads/")
            refpath = common / ref
            head = refpath.read_text().strip() if refpath.is_file() else "unborn"
            packed = common / "packed-refs"
            if head == "unborn" and packed.is_file():
                head = next((line.split()[0] for line in packed.read_text().splitlines()
                             if line.endswith(" " + ref)), "unborn")
        return dict(repo_key=str(common), worktree=str(root), branch=branch, head=head)
    return None


def cached_context_items(conn, checkout, deadline):
    key, cwd = checkout["repo_key"], checkout["worktree"]
    items = cached_items(conn, key)
    known = conn.execute("SELECT * FROM repo WHERE repo_key=?", (key,)).fetchone()
    if known is None:
        return [], ""
    checked = known["radar_checked_at"] or ""
    if Path(key).is_relative_to(_temp_root()):
        return [], checked
    status = _git(cwd, ["--no-optional-locks", "status", "--porcelain",
                        "--untracked-files=all"], deadline)
    if status is not None and time.monotonic() < deadline:
        items = [i for i in items if not (i["kind"] == "uncommitted" and i["worktree"] == cwd)]
        known = conn.execute("SELECT * FROM repo WHERE repo_key=?", (key,)).fetchone()
        if status and known:
            branch = checkout["branch"]
            identity = f"{key}|uncommitted|{branch}"
            if cwd != known["toplevel"]:
                identity += "|" + cwd
            item_id = hashlib.sha1(identity.encode()).hexdigest()[:8]
            fingerprint = checkout["head"] + "|" + hashlib.sha1(status.encode()).hexdigest()
            if not ledger.is_dismissed(conn, item_id, fingerprint):
                last = ledger.last_session(conn, key, branch)
                text = status_text(status)
                if cwd != known["toplevel"]:
                    text += " (" + _short_path(cwd) + ")"
                items.append(dict(id=item_id, repo_key=key, repo_name=known["repo_name"],
                    repo_path=known["toplevel"], worktree=cwd, branch=branch, kind="uncommitted",
                    text=text, last_ts=last.get("last_ts") or "", session_id=last.get("session_id") or "",
                    fingerprint=fingerprint))
    return ordered(items), checked


def status_text(status):
    lines = status.splitlines()
    untracked = sum(line.startswith("??") for line in lines)
    changed = len(lines) - untracked
    if changed and untracked:
        return f"uncommitted: {changed} changed, {untracked} untracked"
    if changed:
        return f"uncommitted: {changed} files"
    return f"{untracked} untracked files"
