"""Deterministic session facts and tool evidence, without result text storage."""
from __future__ import annotations

import gzip
import json
import os
import re
import shlex
from pathlib import Path


def _string(value):
    return value if isinstance(value, str) else ""


def _records(path, start, end):
    p = Path(path)
    opener = gzip.open if p.suffix == ".gz" else open
    with opener(p, "rb") as fh:
        size = fh.seek(0, os.SEEK_END) if end is None else end
        fh.seek(start if 0 <= start <= size else 0)
        for line in fh:
            if fh.tell() > size:
                break
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(record, dict):
                yield record


def _strip_heredocs(command):
    # Preserve the opener/terminator shell wrapper, but never parse body text.
    lines = command.splitlines(keepends=True)
    output = []
    pending = []
    for line in lines:
        if pending:
            delimiter, tabs = pending[0]
            if (line.lstrip("\t") if tabs else line).rstrip("\r\n") == delimiter:
                pending.pop(0)
            continue
        pattern = r"<<(-?)[ \t]*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z_0-9]*))"
        for match in re.finditer(pattern, line):
            pending.append((next(v for v in match.groups()[1:] if v is not None), bool(match[1])))
        output.append(re.sub(pattern, "", line) if pending else line)
    return "".join(output)


def _operator_tokens(command):
    # Mark only unquoted shell operators before shlex removes quote provenance.
    prefix = "__diary_operator_"
    while prefix in command:
        prefix += "_"
    marked, operators = [], {}
    quote = None
    i = 0
    while i < len(command):
        char = command[i]
        if quote is None and char == "#" and (i == 0 or command[i - 1] in " \t\r\n;&|"):
            newline = command.find("\n", i)
            if newline < 0:
                break
            i = newline
            continue
        if quote is None:
            # Consume unquoted redirection operators and their target before
            # shell separators (notably the ampersand in 2>&1) are marked.
            fd = r"[0-9]*" if i == 0 or command[i - 1] in " \t\r\n;&|" else ""
            redir = re.match(r"(?:" + fd + r"(?:>>?|<<?)[&]?|&>>?)", command[i:])
            if redir:
                i += len(redir[0])
                while i < len(command) and command[i] in " \t":
                    i += 1
                target_quote = None
                while i < len(command):
                    c = command[i]
                    if c == "\\" and target_quote != "'":
                        i += 2
                        continue
                    if c in ("'", '"'):
                        if target_quote == c:
                            target_quote = None
                        elif target_quote is None:
                            target_quote = c
                    elif target_quote is None and c in " \t\r\n;&|<>":
                        break
                    i += 1
                marked.append(" ")
                continue
        if char == "\\" and quote != "'":
            marked.append(command[i:i + 2])
            i += 2
            continue
        if char in ("'", '"'):
            if quote == char:
                quote = None
            elif quote is None:
                quote = char
        if quote is None and char in ";&|\n":
            operator = char
            if char in "&|" and command[i:i + 2] == char * 2:
                operator *= 2
                i += 1
            marker = prefix + str(len(operators))
            operators[marker] = operator
            marked.append(" " + marker + " ")
        else:
            marked.append(char)
        i += 1
    lexer = shlex.shlex("".join(marked), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    for token in lexer:
        yield token, operators.get(token)


def _commands(command, cwd):
    segments, words, piped = [], [], False
    try:
        previous = None
        for token, operator in _operator_tokens(_strip_heredocs(command)):
            if operator:
                if words and not piped:
                    segments.append(words)
                words = []
                # A newline immediately after a pipe continues its RHS.
                if operator != "\n" or previous != "|":
                    piped = operator == "|"
                    previous = operator
            else:
                words.append(token)
                previous = None
        if words and not piped:
            segments.append(words)
    except ValueError:
        return
    for words in segments:
        if words and words[0] == "env":
            words = words[1:]
        while words and re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", words[0]):
            words = words[1:]
        if not words:
            continue
        if words[0] == "cd":
            if len(words) > 1 and words[1] != "-":
                target = os.path.expanduser(os.path.expandvars(words[1]))
                cwd = os.path.normpath(os.path.join(cwd, target))
            continue
        yield words, cwd


def _normalized(words, cwd):
    tool, args = words[0], words[1:]
    value_flags = (("-C", "-c", "--git-dir", "--work-tree", "--namespace")
                   if tool == "git" else ("-R", "--repo", "--hostname"))
    while args and args[0].startswith("-"):
        option = args.pop(0)
        if option == "--":
            break
        if option in value_flags and args:
            value = args.pop(0)
            if tool == "git" and option == "-C":
                cwd = os.path.normpath(os.path.join(cwd, os.path.expanduser(os.path.expandvars(value))))
    return [tool, *args], cwd


def _detail(words):
    safe, redact_next, bearer_value = [], False, False
    for word in words:
        word = re.sub(r"(://)[^/@\s]+@", r"\1***@", word)
        if redact_next:
            safe.append("***")
            redact_next = bearer_value and word.lower() in ("bearer", "basic")
            bearer_value = False
            continue
        match = re.match(r"(?i)^(--token=|PRIVATE-TOKEN:|Authorization:)(.*)", word)
        if match:
            safe.append(match[1] + ("***" if match[2] else ""))
            redact_next = not bool(match[2]) or (match[1].lower() == "authorization:" and match[2].strip().lower() in ("bearer", "basic"))
            bearer_value = match[1].lower() == "authorization:"
        else:
            header = re.search(r"(?i)(PRIVATE-TOKEN:|Authorization:)\s*(.*)", word)
            word = re.sub(r"(?i)((?:PRIVATE-TOKEN:|Authorization:)\s*(?:Bearer\s+|Basic\s+)?)\S+",
                          r"\1***", word)
            word = re.sub(r"(?i)(--token=|\btoken=)[^&\s]+", r"\1***", word)
            safe.append(word)
            redact_next = word in ("--token", "-t")
            if header:
                value = header[2].strip().lower()
                redact_next = not value or value in ("bearer", "basic")
                bearer_value = header[1].lower() == "authorization:"
    return shlex.join(safe)[:300]


def _mr_event(words, result, branch):
    if len(words) < 3:
        return None
    kind, fallback = None, ""
    if words[:2] in (["glab", "mr"], ["gh", "pr"]) and words[2] in ("create", "merge"):
        kind = words[2]
    elif words[:2] == ["glab", "api"]:
        method = "GET"
        path = ""
        args = iter(words[2:])
        for arg in args:
            if arg in ("-X", "--method"):
                method = next(args, "").upper()
            elif arg in ("--hostname", "-H", "--header", "-f", "-F", "--field", "--raw-field"):
                next(args, None)
            elif arg.startswith("--method="):
                method = arg.split("=", 1)[1].upper()
            elif re.fullmatch(r"/?projects/[^/]+/merge_requests(?:/[^/]+/merge)?", arg):
                path = arg
        if method == "POST" and re.fullmatch(r"/?projects/[^/]+/merge_requests", path):
            kind = "create"
        elif method == "PUT" and path.endswith("/merge"):
            kind = "merge"
        fallback = path
    if kind:
        url = re.search(r'"web_url"\s*:\s*"([^"]+)"', result)
        if url:
            ref = url[1].replace(r"\/", "/")
        else:
            url = re.search(r"https?://[^\s<>\"]+", result) if not fallback else None
            ref = url[0] if url else fallback
        return "mr_" + kind, ref, branch


def _git_event(words, result, branch):
    if len(words) < 2:
        return None
    cmd, args = words[1], words[2:]
    if cmd == "commit":
        match = re.search(r"\[([^\s\]]+) (?:\(root-commit\) )?([0-9a-f]{4,40})\]", result)
        return "commit", match[2] if match else "", match[1] if match else branch
    if cmd == "push":
        # Skip option values, then the remote. The first remaining ref is enough.
        positional = []
        skip = False
        for arg in args:
            if skip:
                skip = False
            elif arg in ("--repo", "--receive-pack", "--exec", "-o", "--push-option"):
                skip = True
            elif not arg.startswith("-"):
                positional.append(arg)
        match = re.search(r"\S+\s+([^\s]+)\s+->\s+([^\s]+)", result)
        ref = positional[1] if len(positional) > 1 else (match[2] if match else branch)
        ref = ref.split(":")[-1] or branch
        if ref == "HEAD":
            ref = branch
        return "push", ref, branch
    if cmd in ("checkout", "switch", "worktree"):
        flags = ("-b", "-B") if cmd != "switch" else ("-c", "-C")
        for flag in flags:
            if flag in args and args.index(flag) + 1 < len(args):
                ref = args[args.index(flag) + 1]
                return "branch_create", ref, ref
        if cmd != "worktree":
            # A path checkout has no branch transition.
            if "--" in args:
                return None
            refs = [a for a in args if not a.startswith("-")]
            if refs and refs[0] != ".":
                return "checkout", refs[0], refs[0]
    if cmd == "branch" and args and not args[0].startswith("-"):
        return "branch_create", args[0], args[0]
    return None


def extract(path, start=0, end=None) -> dict:
    session = {"session_id": Path(path).name.removesuffix(".gz").removesuffix(".jsonl")}
    events = []
    calls = []
    results = {}
    edited = set()
    for record in _records(path, start, end):
        for source, dest in (("cwd", "cwd"),
                             ("gitBranch", "git_branch"), ("entrypoint", "entrypoint")):
            value = _string(record.get(source))
            if value:
                session[dest] = value
        ts = _string(record.get("timestamp"))
        if ts:
            session["first_ts"] = min(session.get("first_ts", ts), ts)
            session["last_ts"] = max(session.get("last_ts", ts), ts)
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if record.get("type") == "user" and block.get("type") == "tool_result":
                key = _string(block.get("tool_use_id"))
                result = block.get("content")
                if isinstance(result, list):
                    result = "\n".join(_string(b.get("text")) for b in result
                                       if isinstance(b, dict) and b.get("type") == "text")
                if key:
                    results[key] = (_string(result), not bool(block.get("is_error")))
            elif record.get("type") == "assistant" and block.get("type") == "tool_use":
                calls.append((block, ts, _string(record.get("cwd")) or session.get("cwd", ""),
                              _string(record.get("gitBranch")) or session.get("git_branch", "")))
    for block, ts, cwd, branch in calls:
        inp = block.get("input")
        if not isinstance(inp, dict):
            continue
        result, ok = results.get(_string(block.get("id")), ("", None))
        name = block.get("name")
        if name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            path = _string(inp.get("file_path"))
            if path and path not in edited:
                edited.add(path)
                events.append(dict(ts=ts, kind="file_edit", cwd=cwd, branch=branch,
                                   ref=path, detail=path[:300], ok=ok))
        elif name == "Bash" and ok is not None:
            command = _string(inp.get("command"))
            for original, effective in _commands(command, cwd):
                words, effective = _normalized(original, effective)
                parsed = None
                if words[0] == "git":
                    parsed = _git_event(words, result, branch)
                elif words[0] in ("gh", "glab"):
                    parsed = _mr_event(words, result, branch)
                if parsed:
                    kind, ref, event_branch = parsed
                    events.append(dict(ts=ts, kind=kind, cwd=effective, branch=event_branch,
                                       ref=ref, detail=_detail(original), ok=ok))
    return {"session": session, "events": events}
