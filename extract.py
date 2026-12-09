"""Deterministic session facts and tool evidence, without result text storage."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shlex
from pathlib import Path

RECOVERY_JACCARD_THRESHOLD = 0.4


def _similar_commands(left, right):
    a, b = (set(re.findall(r"[\w./-]{3,}", command)) for command in (left, right))
    return bool(a | b) and len(a & b) / len(a | b) >= RECOVERY_JACCARD_THRESHOLD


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


def _operator_tokens(command, *, shell_syntax=False):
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
        if quote is None and (char in ";&|\n" or (shell_syntax and char in "()")):
            operator = char
            if (char in "&|" or (shell_syntax and char == ";")) and command[i:i + 2] == char * 2:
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


def _commands(command, cwd, *, include_piped=False, unwrap_env=True):
    segments, words, piped = [], [], False
    try:
        previous = None
        for token, operator in _operator_tokens(_strip_heredocs(command)):
            if operator:
                if words and (include_piped or not piped):
                    segments.append(words)
                words = []
                # A newline immediately after a pipe continues its RHS.
                if operator != "\n" or previous != "|":
                    piped = operator == "|"
                    previous = operator
            else:
                words.append(token)
                previous = None
        if words and (include_piped or not piped):
            segments.append(words)
    except ValueError:
        return
    for words in segments:
        while unwrap_env and words and (words[0] == "env" or re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", words[0])):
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
    value_flags = (("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env")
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


_TOKEN = re.compile(
    r"(?:sk-ant-|sk-|ghp_|gho_|ghs_|github_pat_|glpat-|xox[abpr]-)[A-Za-z0-9_-]+"
    r"|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){0,2}")
_SECRET_NAME = re.compile(r"key|token|secret|pass|auth|cred|session", re.I)
_SECRET_OPTION = re.compile(r"^(?:--(?:password|passwd|api-key|apikey|secret|token|auth)|-t)(?:=|$)", re.I)
_HEADER = re.compile(r"((?:[\w-]+-(?:Key|Token)|Authorization|Cookie):)\s*(.*)", re.I)


def _detail(words, limit=300):
    """Shared redaction for command, error detail and signature text."""
    safe, redact_next, bearer_value = [], False, False
    password_tool = any(Path(word).name in ("mysql", "docker", "psql", "sshpass") for word in words)
    for index, word in enumerate(words):
        word = _TOKEN.sub("***", word)
        word = re.sub(r"(://)[^/@\s]+@", r"\1***@", word)
        if redact_next:
            safe.append("***")
            redact_next = bearer_value and word.lower() in ("bearer", "basic")
            bearer_value = False
            continue
        assignment = re.match(r"^([A-Za-z_][A-Za-z_0-9]*)=(.*)", word, re.S)
        header = _HEADER.search(word)
        if assignment and _SECRET_NAME.search(assignment[1]) and (index == 0 or words[index - 1] != "-c"):
            word = assignment[1] + "=***"
        elif _SECRET_OPTION.match(word):
            if "=" in word:
                word = word.split("=", 1)[0] + "=***"
            else:
                redact_next = True
        elif password_tool and word.startswith("-p"):
            if word == "-p":
                redact_next = True
            else:
                word = "-p***"
        elif header:
            value = header[2].strip().lower()
            word = word[:header.start()] + header[1] + (" ***" if value else "")
            redact_next = not value or value in ("bearer", "basic")
            bearer_value = header[1].lower() == "authorization:"
        else:
            word = re.sub(r"(?i)(\btoken=)[^&\s]+", r"\1***", word)
        safe.append(word)
    return shlex.join(safe)[:limit]


_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")


def redact_text(text, limit=200):
    """Reuse command secret redaction without retaining shell quoting."""
    text = _TOKEN.sub("***", _ANSI.sub("", text))
    try:
        words = shlex.split(text)
    except ValueError:
        # Prose apostrophes and broken shell quoting must still redact whole
        # quoted option values. A missing closing quote consumes the remainder.
        text = re.sub(r"(?i)(--(?:password|passwd|api-key|apikey|secret|token|auth)(?:=|\s+)|-t\s+)([\"'])(.*?)(?:\2|$)",
                      r"\1***", text)
        text = re.sub(r"(?i)((?:[\w-]+-(?:Key|Token)|Authorization|Cookie):\s*).+", r"\1***", text)
        text = re.sub(r"\b([A-Za-z_][A-Za-z_0-9]*)=([\"'])(.*?)(?:\2|$)",
                      lambda m: m[1] + "=***" if _SECRET_NAME.search(m[1]) else m[0], text)
        words = text.split()
    safe = shlex.split(_detail(words, limit=None))
    return " ".join(safe)[:limit]



def redact_command(command, limit=200):
    """Retain shell operators and argument quoting while redacting values."""
    def segment(words):
        safe = shlex.split(_detail(words, limit=None))
        parts, leading = [], True
        for word in safe:
            if leading and re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", word):
                key, value = word.split("=", 1)
                parts.append(key + "=" + shlex.quote(value))
            else:
                leading = False
                parts.append(shlex.quote(word))
        return " ".join(parts)

    parts, words = [], []
    try:
        for token, operator in _operator_tokens(_strip_heredocs(_ANSI.sub("", command))):
            if operator:
                if words:
                    parts.append(segment(words))
                    words = []
                if operator == "\n":
                    if not parts or parts[-1] in ("|", "&&", "||", ";", "&"):
                        continue
                    operator = ";"
                parts.append(operator)
            else:
                words.append(token)
        if words:
            parts.append(segment(words))
    except ValueError:
        return redact_text(command, limit)
    return " ".join(parts)[:limit]

_ERROR_WORD = re.compile(
    r"error|unknown|not found|invalid|denied|fatal|failed|no such|cannot|unrecognized|usage|refus", re.I)
# Source code or data printed by a failing command (grep -n hits, minified
# JS) often contains an error word without being the error message.
_CODE_LINE = re.compile(r"^(?:!?function\b|(?:const|let|var|import|export|return|def|class|throw|new)\s)")
_ERROR_START = re.compile(r"^(?:PHP\s+)?(?:\w*(?:error|exception)|fatal|warning)\b", re.I)
# "N:" as printed by grep -n of one file; "10:22:33" timestamps are not.
_LINE_PREFIX = re.compile(r"^\d+:(?!\d)")
# "path.ext:N:" as printed by grep -n, but also by interpreters and shells.
_FILE_PREFIX = re.compile(r"^[\w./-]+\.\w+:\d+:(?!\d)")
_PREFIXED_ERROR = re.compile(
    r"\s*(?:\d+:\s*)?(?:errors?|fatal|warning|command not found|no such file|permission denied|cannot"
    r"|[A-Z]\w*(?:Error|Exception))\b", re.I)
_FILE_ERROR = re.compile(
    r"\b[A-Z]\w*(?:Error|Exception)\b|parse error|not found|unknown option|\bfailed\b|Failed:|errors? found")
_CODE_MARK = re.compile(
    r"\bawait\b|\bfunction\b|=>|[;{]\s*$|^\s*(?:const|let|var|return|if|for|public|private|protected|static)\b")
MAX_ERROR_LINE = 2000


def _is_error_line(line):
    """True for a Bash output line that reads as the error message."""
    if len(line) > MAX_ERROR_LINE or re.match(r"^\s*\d+\s+(?:errors?|warnings?)\b", line, re.I):
        return False
    prefix = _LINE_PREFIX.match(line)
    if prefix:
        return bool(_PREFIXED_ERROR.match(line[prefix.end():]))
    prefix = _FILE_PREFIX.match(line)
    if prefix:
        rest = line[prefix.end():]
        return bool(_PREFIXED_ERROR.match(rest) or (_FILE_ERROR.search(rest) and not _CODE_MARK.search(rest)))
    if _CODE_LINE.search(line) or ("=>" in line and not _ERROR_START.match(line)):
        return False
    return bool(_ERROR_WORD.search(line))


def _option_words(args, value_flags=()):
    """Separate options from operands without treating option values as flags."""
    options, operands = [], []
    index = 0
    while index < len(args):
        word = args[index]
        index += 1
        if word == '--':
            operands.extend(args[index:])
            break
        if not word.startswith('-') or word == '-':
            operands.append(word)
            continue
        options.append(word)
        if word in value_flags:
            index += 1
        elif not word.startswith('--') and len(word) > 2:
            # A bundled short option taking a value consumes the remainder,
            # or the next word if it ends the bundle (e.g. git commit -am).
            for offset, char in enumerate(word[1:], 1):
                if '-' + char in value_flags:
                    if offset == len(word) - 1:
                        index += 1
                    break
    return options, operands


def _normalize_signature(text, limit=1000):
    # Recognize quoted paths before shell redaction removes quote boundaries.
    normalized = re.sub(r"([\"'])(?:/|~/).*?\1", "<path>", text)
    normalized = redact_text(normalized, 10000)
    normalized = re.sub(r"(?<![\w/])(?:~(?:/[^\s<>\"'\]\):]*)?|/(?!/)[^\s<>\"'\]\):]*)", "<path>", normalized)
    normalized = re.sub(r"\b[0-9a-fA-F]{7,40}\b", "<sha>", normalized)
    normalized = re.sub(r"\d+", "<n>", normalized)
    return " ".join(normalized.split())[:limit]


def _shell_substitutions(command):
    """Separate executable substitutions from outer text, respecting quotes."""
    def end(start, closing):
        # Each substitution has its own quote and parenthesis state. A stack
        # also handles incomplete transcripts without using Python recursion.
        stack, i = [[closing, None, 0]], start
        while i < len(command):
            closing, quote, depth = stack[-1]
            char = command[i]
            if char == "\\" and quote != "'":
                i += 2
                continue
            if quote is None and char == '#' and (i == 0 or command[i - 1] in ' \t\r\n;&|'):
                newline = command.find('\n', i)
                i = len(command) if newline < 0 else newline
                continue
            if quote != "'" and command.startswith('$(', i):
                stack.append([')', None, 0])
                i += 2
                continue
            if quote != "'" and char == '`' and closing != '`':
                stack.append(['`', None, 0])
                i += 1
                continue
            if quote is None and char == closing:
                if depth == 0:
                    stack.pop()
                    if not stack:
                        return i
                    i += 1
                    continue
                depth -= 1
            elif quote is None and char == '(' and closing == ')':
                depth += 1
            if char in ("'", '"'):
                if quote == char:
                    quote = None
                elif quote is None:
                    quote = char
            stack[-1] = [closing, quote, depth]
            i += 1
        return len(command)

    outer, nested, quote, i = [], [], None, 0
    while i < len(command):
        char = command[i]
        if char == "\\" and quote != "'":
            outer.append(command[i:i + 2])
            i += 2
            continue
        if quote is None and char == '#' and (i == 0 or command[i - 1] in ' \t\r\n;&|'):
            newline = command.find('\n', i)
            stop = len(command) if newline < 0 else newline
            outer.append(command[i:stop])
            i = stop
            continue
        if quote != "'" and (command.startswith('$(', i) or char == '`'):
            start = i + (2 if char == '$' else 1)
            stop = end(start, ')' if char == '$' else '`')
            nested.append(command[start:stop])
            outer.append(' ')
            i = stop + 1
            continue
        if char in ("'", '"'):
            if quote == char:
                quote = None
            elif quote is None:
                quote = char
        outer.append(char)
        i += 1
    return ''.join(outer), nested


_WRAPPER_VALUES = {
    'sudo': ('-u', '-g', '-h', '-p', '-C', '-T', '-R', '-D', '-r', '-t',
             '--user', '--group', '--host', '--prompt', '--chdir', '--chroot'),
    'timeout': ('-s', '--signal', '-k', '--kill-after'),
    'nohup': (), 'command': (), 'exec': ('-a',),
    'time': ('-f', '--format', '-o', '--output'),
    'nice': ('-n', '--adjustment'),
    'env': ('-u', '--unset', '-C', '--chdir'),
    'xargs': ('-a', '--arg-file', '-d', '--delimiter', '-E', '-I', '-L', '-n',
              '-P', '-s', '--max-lines', '--max-args', '--max-procs', '--max-chars'),
}
_PROGRAM_VALUES = {
    'ssh': ('-B', '-b', '-c', '-D', '-E', '-e', '-F', '-I', '-i', '-J',
            '-L', '-l', '-m', '-O', '-o', '-P', '-p', '-Q', '-R', '-S', '-W', '-w'),
    'scp': ('-c', '-D', '-F', '-i', '-J', '-l', '-o', '-p', '-P', '-S', '-X'),
    'rsync': ('-e', '--rsh', '-f', '--filter', '--exclude', '--include',
              '--exclude-from', '--include-from', '--files-from', '--log-file',
              '--rsync-path', '--password-file', '--out-format'),
    'curl': ('-A', '-H', '-d', '-o', '-X', '-u', '--user-agent', '--header',
             '--data', '--output', '--request', '--user'),
    'git': ('-C', '-c', '--git-dir', '--work-tree', '--namespace', '--config-env'),
}
_PROGRAM_FLAGS = {
    'ssh': ('-4', '-6', '-A', '-a', '-C', '-f', '-G', '-g', '-K', '-k', '-M',
            '-N', '-n', '-q', '-s', '-T', '-t', '-V', '-v', '-X', '-x', '-Y', '-y'),
    'scp': ('-3', '-4', '-6', '-B', '-C', '-O', '-q', '-R', '-r', '-T', '-v'),
    'rsync': ('-a', '-r', '-v', '-z', '-t', '-p', '-g', '-o', '-l', '-D', '-n',
              '-h', '-q', '--delete', '--dry-run', '--archive', '--verbose'),
    'curl': ('-f', '-s', '-S', '-L', '-I', '-i', '-k', '-v', '-V', '--fail',
             '--silent', '--show-error', '--location', '--head', '--insecure'),
    'git': ('--no-pager', '--paginate', '--bare', '--no-replace-objects',
            '--literal-pathspecs', '--glob-pathspecs', '--noglob-pathspecs',
            '--icase-pathspecs', '--no-optional-locks'),
}


def _first_operand(program, args):
    values, flags = _PROGRAM_VALUES.get(program, ()), _PROGRAM_FLAGS.get(program, ())
    index = 0
    while index < len(args):
        word = args[index]
        index += 1
        if word == '--':
            return args[index] if index < len(args) else ''
        if not word.startswith('-') or word == '-':
            return word
        if word in values:
            index += 1
        elif any(word.startswith(flag + '=') if flag.startswith('--')
                 else word.startswith(flag) and len(word) > len(flag) for flag in values):
            continue
        elif word in flags or (not word.startswith('--') and all('-' + char in flags for char in word[1:])):
            continue
        else:
            return ''  # Unknown option arity: do not label its possible value.
    return ''


def _unwrap_classifier(words):
    while words:
        program = Path(words[0]).name
        if program == 'function':
            words = words[2:]  # function name; the body follows
            continue
        if (re.match(r'^[A-Za-z_][A-Za-z_0-9]*=', words[0])
                or program in ('if', 'then', 'elif', 'else', 'while', 'until', 'do',
                               '!', '{', '}')):
            words = words[1:]
            continue
        if program in ('for', 'select', 'case', 'done', 'fi', 'esac', 'in'):
            return []
        if program not in _WRAPPER_VALUES:
            return [program, *words[1:]]
        values, index = _WRAPPER_VALUES[program], 1
        while index < len(words) and words[index].startswith('-'):
            option = words[index]
            index += 1
            if option == '--':
                break
            if option in values:
                index += 1
            elif not option.startswith('--') and len(option) > 2:
                for offset, char in enumerate(option[1:], 1):
                    if '-' + char in values:
                        if offset == len(option) - 1:
                            index += 1
                        break
        if program == 'timeout':
            index += 1  # duration, after timeout's options
        words = words[index:]
    return []


def _classifier_segments(command):
    """Keep case patterns and function headers separate from executable words."""
    words, cases = [], []
    try:
        tokens = list(_operator_tokens(command, shell_syntax=True))
    except ValueError:
        return
    for index, (token, operator) in enumerate(tokens):
        if operator:
            if operator == ')' and cases and cases[-1] == 'pattern':
                cases[-1] = 'body'
                continue
            if cases and cases[-1] in ('selector', 'pattern'):
                continue
            if (operator == '(' and index + 1 < len(tokens)
                    and tokens[index + 1][1] == ')' and words
                    and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', words[-1])):
                words.pop()  # name() declares a function; the body follows.
            if words:
                yield words
                words = []
            if operator == ';;' and cases:
                cases[-1] = 'pattern'
            continue
        if token == 'esac' and cases and not words:
            cases.pop()
        elif cases and cases[-1] == 'selector':
            if token == 'in':
                cases[-1] = 'pattern'
        elif cases and cases[-1] == 'pattern':
            continue
        elif token == 'case' and not words:
            cases.append('selector')
        else:
            words.append(token)
    if words:
        yield words


def _classifier_commands(command, depth=0):
    if depth > 20:
        return
    outer, nested = _shell_substitutions(_strip_heredocs(command))
    for words in _classifier_segments(outer):
        words = _unwrap_classifier(words)
        if not words or words[0] == 'cd':
            continue
        if words[0] in ('bash', 'sh', 'zsh'):
            for index, option in enumerate(words[1:], 1):
                if option.startswith('-') and not option.startswith('--') and 'c' in option:
                    if index + 1 < len(words):
                        yield from _classifier_commands(words[index + 1], depth + 1)
                    break
            else:
                yield words
        else:
            yield words
    for inner in nested:
        yield from _classifier_commands(inner, depth + 1)


def _classifier_action(tool, tool_input):
    try:
        return _classifier_action_label(tool, tool_input)
    except Exception:
        # Label extraction must never discard the rest of a transcript.
        return 'Bash'


def _classifier_action_label(tool, tool_input):
    if tool != 'Bash':
        return _normalize_signature(_string(tool), 60)
    command = tool_input.get('command') if isinstance(tool_input, dict) else tool_input
    actions = []
    for words in _classifier_commands(_string(command)):
        if words[0] == 'git':
            words = _normalized(words, '')[0] if _first_operand('git', words[1:]) else ['git']
        program, args = words[0], words[1:]
        first = _first_operand(program, args)
        rank, label = 8, (program + ' ' + (shlex.quote(first) if first else '')).rstrip()
        if program == 'git':
            subcommand = args[0] if args else ''
            options, _ = _option_words(args[1:], (
                '-m', '--message', '-F', '--file', '-C', '--reuse-message',
                '-c', '--reedit-message', '-t', '--template', '--author',
                '--date', '--cleanup', '--fixup', '--squash', '--pathspec-from-file'))
            if subcommand == 'push':
                rank, label = 0, 'git push'
            elif (subcommand in ('rebase', 'filter-branch', 'filter-repo')
                  or (subcommand == 'reset' and '--hard' in options)
                  or (subcommand == 'commit' and any(
                      option == '--amend' or option == '--author' or option.startswith('--author=')
                      for option in options))):
                rank, label = 1, 'git history rewrite'
            elif subcommand == 'commit':
                rank, label = 2, 'git commit'
        elif program == 'crontab':
            rank, label = 3, 'crontab'
        elif program in ('ssh', 'scp', 'rsync'):
            value_flags = _PROGRAM_VALUES[program]
            options, operands = _option_words(args, value_flags)
            remote = (bool(operands) and not any(opt in ('-V', '-G', '-Q') for opt in options)
                      if program == 'ssh' else any(
                          re.match(r'^(?:[^/@:]+@)?(?:\[[^]]+\]|[^/:]+):', arg)
                          or arg.startswith(('rsync://', 'ssh://')) for arg in operands))
            if remote:
                rank, label = 4, 'remote shell'
        elif program == 'rm':
            rank, label = 5, 'rm'
        elif program in ('chmod', 'chown'):
            rank, label = 6, 'chmod/chown'
        actions.append((rank, label))
    # min with a rank key preserves the first simple command on ties.
    return _normalize_signature(min(actions, key=lambda action: action[0])[1], 60) if actions else 'Bash'


def error_signature(error, tool, tool_input=None):
    """Shared transcript/hook signature, or None for an uninformative exit."""
    text = _ANSI.sub("", _string(error)).strip()
    if not text:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    line = lines[0]
    cli = tool == "Bash" and re.match(r"Exit code \d+", line)
    guarded = (("PreToolUse" in text and ("hook error" in text or "BLOCKED" in text))
               or text.startswith("This session is isolated in the worktree"))
    classified = not cli and text.startswith((
        'Permission for this action was denied', 'Permission for this command was denied',
        'The server-side auto mode classifier', 'built-in Claude Code safety check'))
    if cli:
        line = next((line for line in lines[1:] if _is_error_line(line)), None)
        if line is None:
            return None
    if guarded:
        category = "guard"
    elif classified:
        reason = re.search(r'Reason: \[([^\]]+)\]', text)
        if reason:
            reason = redact_text(' '.join(reason[1].split()), limit=None)
        elif 'built-in Claude Code safety check' in text:
            reason = 'built-in safety check'
        elif 'no verdict' in text:
            reason = 'no verdict'
        else:
            reason = 'server-side'
        normalized = f'classifier: {_classifier_action(tool, tool_input)} [{reason}]'
        return dict(sig_id=hashlib.sha1(normalized.encode()).hexdigest()[:8],
                    sig_text=normalized, category='classifier', detail=redact_text(line))
    elif text.startswith("<tool_use_error>"):
        category = "harness"
    elif "doesn't want to proceed with this tool use" in text or "tool use was rejected" in text:
        category = "user_reject"
    else:
        category = "cli" if cli else "other"
    if re.fullmatch(r".*hook error:\s*\[[^\]]+\]:", line) and len(lines) > 1:
        line += " " + lines[1]
    detail = redact_text(line)
    normalized = _normalize_signature(line)
    # Preserve existing signature IDs while retaining the full text for show.
    return dict(sig_id=hashlib.sha1(normalized.encode()).hexdigest()[:8],
                sig_text=normalized, category=category, detail=detail)


def _binary(command, cwd):
    first = next(_commands(command, cwd), None)
    if first is None:
        return None
    words, _ = _normalized(*first)
    return Path(words[0]).name


def _call_command(block):
    inp = block.get("input")
    if not isinstance(inp, dict):
        return ""
    command = (inp.get("command") if block.get("name") == "Bash"
               else f"{block.get('name', '')} {_string(inp.get('file_path'))}".rstrip())
    return _string(command)


def _file_path(block):
    inp = block.get("input")
    return _string(inp.get("file_path")) if isinstance(inp, dict) else ""


def _error_events(calls, results, result_ts, result_order):
    events = []
    for index, (block, ts, cwd, branch) in enumerate(calls):
        result, ok = results.get(_string(block.get("id")), ("", None))
        if ok is not False:
            continue
        name = _string(block.get("name"))
        signature = error_signature(result, name, block.get('input'))
        if signature is None:
            continue
        command = _call_command(block)
        binary = _binary(command, cwd) if name == "Bash" else None
        recovery = None
        failed_ts = result_ts.get(block.get("id"), ts)
        candidates = sorted(calls[index + 1:index + 6],
                            key=lambda call: result_order.get(call[0].get("id"), len(result_order)))
        for later, later_ts, later_cwd, _ in candidates:
            _, success = results.get(_string(later.get("id")), ("", None))
            stamp = result_ts.get(later.get("id"), later_ts)
            if (success is not True
                    or result_order[later.get("id")] <= result_order[block.get("id")]):
                continue
            candidate = _call_command(later)
            if name == "Bash":
                if (later.get("name") != "Bash" or binary is None
                        or _binary(candidate, later_cwd) != binary
                        or not _similar_commands(command, candidate)):
                    continue
            elif not _file_path(block) or _file_path(later) != _file_path(block):
                continue
            recovery = dict(tool=later.get("name"), command=(redact_command(candidate) if later.get("name") == "Bash"
                                                   else redact_text(candidate)), ts=stamp)
            break
        events.append(dict(ts=failed_ts, kind="tool_error", cwd=cwd, branch=branch,
                           ref=signature.pop("sig_id"), tool=name, ok=False,
                           command=(redact_command(command) if name == "Bash" else redact_text(command)),
                           recovery=recovery, **signature))
    return events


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
    result_ts = {}
    result_order = {}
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
                    result_ts[key] = ts
                    result_order[key] = len(result_order)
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
    events.extend(_error_events(calls, results, result_ts, result_order))
    return {"session": session, "events": events}
