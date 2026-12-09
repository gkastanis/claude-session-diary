"""Friction evidence and hooks, using generated transcripts and temporary state."""
import datetime as dt
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

import cli
import extract
import hint
import ledger
from test_extract import _record, _write


def pair(key, tool='Bash', command='git status', error=None, ts='2026-11-27T12:00:00Z', cwd=''):
    inp = {'command': command} if tool == 'Bash' else {'file_path': command}
    return [_record('assistant', [{'type': 'tool_use', 'id': key, 'name': tool, 'input': inp}], timestamp=ts, cwd=cwd),
            _record('user', [{'type': 'tool_result', 'tool_use_id': key, 'is_error': error is not None,
                              'content': '' if error is None else error}], timestamp=ts, cwd=cwd)]


def errors(tmp_path, records, **kwargs):
    return [e for e in extract.extract(_write(tmp_path / 'fixture.jsonl', records), **kwargs)['events']
            if e['kind'] == 'tool_error']


@pytest.mark.parametrize('left,right', [
    ('fatal: /home/alice/repo/file missing', 'fatal: ~/other/file missing'),
    ('fatal: abc1234 missing', 'fatal: 0123456789abcdef missing'),
    ('error 123 at 45', 'error 6 at 789'),
    ('\x1b[31merror\x1b[0m   failed', 'error failed'),
])
def test_signature_normalization(left, right):
    a, b = (extract.error_signature(text, 'Bash') for text in (left, right))
    assert a['sig_id'] == b['sig_id']
    assert len(a['sig_id']) == 8


def test_signature_error_pick():
    item = extract.error_signature('Exit code 128\n\nprogress 2\nFATAL: bad repo\nerror later', 'Bash')
    assert item['sig_text'] == 'FATAL: bad repo' and item['category'] == 'cli'
    assert extract.error_signature('Exit code 1\n\n2 passed', 'Bash') is None
    assert extract.error_signature('', 'Read') is None
    assert len(extract.error_signature('error ' + 'x' * 500, 'Bash')['detail']) == 200


@pytest.mark.parametrize('text,category', [
    ('PreToolUse hook error: refused', 'guard'),
    ('PreToolUse BLOCKED', 'guard'),
    ('This session is isolated in the worktree /tmp/work', 'guard'),
    ('Permission for this action was denied by the auto mode classifier', 'classifier'),
    ('built-in Claude Code safety check', 'classifier'),
    ('<tool_use_error>not read yet', 'harness'),
    ("User doesn't want to proceed with this tool use", 'user_reject'),
    ('tool use was rejected', 'user_reject'),
    ('Exit code 1\nerror: bad', 'cli'),
    ('anything else', 'other'),
    ('<tool_use_error>PreToolUse hook error', 'guard'),
    ('<tool_use_error>tool use was rejected', 'harness'),
    ('Exit code 1\nerror: tool use was rejected', 'user_reject'),
])
def test_category(text, category):
    assert extract.error_signature(text, 'Bash')['category'] == category


@pytest.mark.parametrize('command', ['git status', 'X=y git --no-pager -C . status',
                                     'X=y env Z=x git -c x=y status', 'cd sub && env X=y git status',
                                     '/usr/bin/git status'])
def test_same_binary(tmp_path, command):
    events = errors(tmp_path, pair('a', command=command + ' --bad', error='error: bad') + pair('b', command=command))
    assert events[0]['recovery']['command'] == command


def test_different_binary_and_five_call_boundary(tmp_path):
    failed = pair('a', error='error: bad')
    assert errors(tmp_path, failed + pair('b', command='python3 test.py'))[0]['recovery'] is None
    middle = sum((pair(str(i), tool='Read') for i in range(4)), [])
    assert errors(tmp_path, failed + middle + pair('b'))[0]['recovery'] is not None
    assert errors(tmp_path, failed + middle + pair('extra', tool='Read') + pair('b'))[0]['recovery'] is None


def test_error_error_success_and_result_ids(tmp_path):
    records = pair('a', error='error one') + pair('b', error='error two') + pair('c')
    events = errors(tmp_path, records)
    assert len(events) == 2 and all(e['recovery'] for e in events)
    # Batched calls/results arrive with reverse result order; IDs determine pairing.
    a, b = pair('a', tool='Read', error='read failed'), pair('b', tool='Edit')
    events = errors(tmp_path, [a[0], b[0], b[1], a[1]])
    assert events[0]['tool'] == 'Read' and events[0]['recovery'] is None


@pytest.mark.parametrize('tool', ['Read', 'Edit', 'WebFetch', 'mcp__anything'])
def test_all_tools_text_blocks(tmp_path, tool):
    events = errors(tmp_path, pair('a', tool=tool, error=[{'type': 'text', 'text': '<tool_use_error>bad'}]) + pair('b', tool=tool))
    assert len(events) == 1 and events[0]['recovery']['tool'] == tool


def test_range_excludes_recovery_and_unpaired_results(tmp_path):
    a = pair('a', error='error: bad')
    path = _write(tmp_path / 'fixture.jsonl', a)
    end = path.stat().st_size
    _write(path, a + pair('b'))
    assert extract.extract(path, end=end)['events'][0]['recovery'] is None
    assert not errors(tmp_path, a[1:])


@pytest.mark.parametrize('secret', ['--token secret1', '-t secret2', 'Authorization: Bearer secret3',
                                   'PRIVATE-TOKEN: secret4', 'https://user:pass@host/r?token=secret5'])
def test_error_and_recovery_redaction(tmp_path, secret):
    event = errors(tmp_path, pair('a', command='git status ' + secret, error='error ' + secret) + pair('b', command='git status ' + secret))[0]
    stored = json.dumps(event)
    assert 'secret' not in stored and 'user:pass' not in stored
    assert len(event['detail']) <= 200 and len(event['recovery']['command']) <= 200


def seed(conn, sid, text='error: failed', category=None, recovery=True, ts=None, repo=None):
    ts = ts or dt.datetime.now(dt.timezone.utc).isoformat()
    signature = extract.error_signature(text, 'Bash')
    event = dict(kind='tool_error', ref=signature.pop('sig_id'), ts=ts, ok=False,
                 cwd=str(repo) if repo else '', branch='main', tool='Bash', command='git bad',
                 recovery=dict(tool='Bash', command='git status', ts=ts) if recovery else None, **signature)
    if category:
        event['category'] = category
    ledger.ingest(conn, {'session': {'cwd': event['cwd']}, 'events': [event]}, sid + '.jsonl')
    return event['ref']


def test_ingest_idempotent_and_muted_preserved(tmp_path):
    with closing(ledger.open_ledger()) as conn:
        sig = seed(conn, 'a', ts='2026-11-27T12:00:00Z')
        assert ledger.set_muted(conn, sig, True)
        seed(conn, 'a', ts='2026-11-27T12:00:00Z')
        seed(conn, 'b', ts='2026-11-26T12:00:00Z')
        seed(conn, 'c', ts='2026-11-28T12:00:00Z')
        detail = ledger.friction_detail(conn, sig)
        assert detail['muted'] == 1
        assert detail['first_ts'] == '2026-11-26T12:00:00Z'
        assert detail['last_ts'] == '2026-11-28T12:00:00Z'
        assert len(detail['occurrences']) == len(detail['recoveries']) == 3
        assert not ledger.set_muted(conn, 'unknown', True)


def test_migrate_slice1_ledger(tmp_path):
    path = tmp_path / 'old.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('''CREATE TABLE event (session_id TEXT NOT NULL, ts TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL, repo_key TEXT, cwd TEXT, branch TEXT, ref TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '', ok INTEGER, UNIQUE(session_id,ts,kind,ref,detail))''')
        conn.execute("INSERT INTO event VALUES ('old','2026','commit',NULL,'','','abcd','git commit',1)")
        conn.commit()
    with closing(ledger.open_ledger(path)) as conn:
        assert conn.execute('SELECT detail, command FROM event').fetchone()[:] == ('git commit', '')
        sig = seed(conn, 'new')
        assert ledger.friction_detail(conn, sig)
    with closing(ledger.open_ledger(path)) as conn:
        assert conn.execute('SELECT count(*) FROM event').fetchone()[0] == 2


def test_group_filters_sort_and_best_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, 'repo_key', lambda cwd: dict(repo_key=cwd, repo_name='repo', toplevel=cwd,
                                                         common_dir=cwd, origin_url='') if cwd else None)
    with closing(ledger.open_ledger()) as conn:
        repo = tmp_path / 'r'
        sig = seed(conn, 'one', repo=repo)
        seed(conn, 'two', repo=repo)
        seed(conn, 'two', ts=(dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=1)).isoformat(), repo=repo)
        old = seed(conn, 'old', text='old error', category='harness', ts='2000-01-01T00:00:00Z')
        rows = ledger.friction(conn)
        assert len(rows) == 1 and rows[0]['sessions'] == 2 and rows[0]['count'] == 3
        assert rows[0]['recovery']['session_id'] == 'two'
        assert rows[0]['detail'] == 'error: failed'
        assert len(ledger.friction(conn, days=None)) == 2
        assert ledger.friction(conn, category='harness') == []
        assert ledger.friction(conn, days=None, category='harness')[0]['sig_id'] == old
        assert ledger.friction(conn, repo_key='missing') == []
        assert ledger.friction(conn, repo_key=str(repo))[0]['sig_id'] == sig
        assert ledger.friction_detail(conn, 'missing') is None


def run_hint(monkeypatch, capsys, session='current', error='error: failed'):
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(dict(
        session_id=session, error=error, tool_name='Bash', tool_input={'command': 'git bad'}, cwd=''))))
    assert hint.main() == 0
    return capsys.readouterr().out


def populate(n=3, note="Read the file before editing.", **kwargs):
    with closing(ledger.open_ledger()) as conn:
        for i in range(n):
            sig = seed(conn, f'earlier{i}', **kwargs)
        if note is not None:
            ledger.set_note(conn, sig, note)
    return sig


def test_hint_exact_shape_once_permissions_and_prune(tmp_path, monkeypatch, capsys):
    populate(ts='2026-11-27T12:00:00Z')
    directory = tmp_path / 'state' / 'hints'
    directory.mkdir()
    stale = directory / 'stale.json'
    stale.write_text('[]')
    os.utime(stale, (0, 0))
    output = json.loads(run_hint(monkeypatch, capsys))
    assert output == {'hookSpecificOutput': {'hookEventName': 'PostToolUseFailure', 'additionalContext':
        'Diary (seen in 3 earlier sessions): Read the file before editing.'}}
    assert not stale.exists()
    assert (directory / 'current.json').stat().st_mode & 0o777 == 0o600
    assert run_hint(monkeypatch, capsys) == ''
    assert run_hint(monkeypatch, capsys, session='another')


@pytest.mark.parametrize('condition', ['few', 'current', 'no_note', 'muted', 'user_reject',
                                       'ledger_off', 'hints_off', 'unknown', 'no_signature'])
def test_hint_failing_conditions(tmp_path, monkeypatch, capsys, condition):
    sig = populate(n=1 if condition == 'few' else 2, note=None if condition == 'no_note' else 'Try a plain command.',
                   category='user_reject' if condition == 'user_reject' else None)
    if condition == 'muted':
        with closing(ledger.open_ledger()) as conn:
            ledger.set_muted(conn, sig, True)
    if condition == 'ledger_off':
        monkeypatch.setenv('SESSION_DIARY_LEDGER', '0')
    if condition == 'hints_off':
        monkeypatch.setenv('SESSION_DIARY_HINTS', '0')
    error = {'unknown': 'different error', 'no_signature': 'Exit code 1\nok'}.get(condition, 'error: failed')
    assert run_hint(monkeypatch, capsys, session='earlier0' if condition == 'current' else 'current', error=error) == ''
    assert not (tmp_path / 'state' / 'hints').exists()


def test_hint_missing_locked_and_malformed(tmp_path, monkeypatch, capsys):
    start = time.monotonic()
    assert run_hint(monkeypatch, capsys) == ''
    assert not ledger.ledger_path().exists()
    assert time.monotonic() - start < 0.2
    populate()
    # A rollback-journal DB allows a real exclusive read lock (WAL readers do not block).
    with closing(sqlite3.connect(ledger.ledger_path())) as conn:
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('BEGIN EXCLUSIVE')
        start = time.monotonic()
        assert run_hint(monkeypatch, capsys) == ''
        assert time.monotonic() - start < 0.3
    monkeypatch.setattr(sys, 'stdin', io.StringIO('{broken'))
    assert hint.main() == 0 and capsys.readouterr().out == ''


def test_hint_slow_query_budget(tmp_path, monkeypatch, capsys):
    populate()
    def slow(*args):
        time.sleep(1)
    monkeypatch.setattr(ledger, 'hint_for', slow)
    start = time.monotonic()
    assert run_hint(monkeypatch, capsys) == ''
    assert time.monotonic() - start < 0.3


def test_hint_bounds_and_unsafe_session(tmp_path, monkeypatch, capsys):
    note = 'x' * 300
    populate(note=note)
    output = json.loads(run_hint(monkeypatch, capsys))['hookSpecificOutput']['additionalContext']
    assert output == 'Diary (seen in 3 earlier sessions): ' + note
    assert run_hint(monkeypatch, capsys, session='../escape') == ''
    assert not (tmp_path / 'state' / 'escape.json').exists()


def test_cli_output_and_unknown_sig(tmp_path, monkeypatch, capsys):
    sig = populate(ts='2026-11-27T12:00:00Z', note=None)
    assert cli.main(['friction', '--all']) == 0
    output = capsys.readouterr().out
    assert output.startswith('sig       sessions  count  last')
    assert sig in output and 'next similar success: git status' in output
    assert all(len(line) <= 110 for line in output.splitlines())
    assert cli.main(['friction', 'show', sig]) == 0
    output = capsys.readouterr().out
    assert 'failed: git bad' in output and 'next similar success: git status' in output and 'session earlier0' in output
    for action in ('mute', 'unmute'):
        assert cli.main(['friction', action, sig]) == 0
        assert action + 'd' in capsys.readouterr().out
    for action in ('show', 'mute', 'unmute'):
        with pytest.raises(SystemExit) as exc:
            cli.main(['friction', action, 'unknown'])
        assert exc.value.code == 2
        assert 'unknown friction signature' in capsys.readouterr().err


def test_hint_shell_real_process(tmp_path):
    populate()
    env = dict(os.environ, SESSION_DIARY_LOG=str(tmp_path / 'log'))
    event = json.dumps(dict(session_id='shell', tool_name='Bash', error='error: failed'))
    result = subprocess.run(['bash', str(Path(hint.__file__).with_suffix('.sh'))], input=event,
                            text=True, capture_output=True, env=env, timeout=2)
    assert result.returncode == 0
    assert json.loads(result.stdout)['hookSpecificOutput']['hookEventName'] == 'PostToolUseFailure'


def test_signature_exact_normalized_text():
    item = extract.error_signature('\x1b[31merror\x1b[0m: /tmp/private/file abcdef123456 42\tfailed', 'Bash')
    assert item['sig_text'] == 'error: <path> <sha> <n> failed'
    assert '\x1b' not in item['detail']


def test_recovery_uses_next_result_not_next_call(tmp_path):
    a = pair('a', error='error')
    b, c = pair('b', command='git status --short'), pair('c', command='git status --porcelain')
    event = errors(tmp_path, a + [b[0], c[0], c[1], b[1]])[0]
    assert event['recovery']['command'] == 'git status --porcelain'
    # A success that already returned before the failure is not recovery evidence.
    assert errors(tmp_path, [a[0], b[0], b[1], a[1]])[0]['recovery'] is None


def test_long_quoted_redaction():
    text = 'error --header "Authorization: Bearer secret-value" ' + 'x' * 500
    item = extract.error_signature(text, 'Bash')
    assert 'secret-value' not in json.dumps(item)
    assert len(item['detail']) == 200


def test_hint_same_session_lock_fails_open(tmp_path, monkeypatch, capsys):
    import fcntl
    populate()
    path = tmp_path / 'state' / 'hints' / 'current.json'
    path.parent.mkdir()
    path.write_text('[]')
    with path.open('r+') as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert run_hint(monkeypatch, capsys) == ''
    assert run_hint(monkeypatch, capsys)


@pytest.mark.parametrize('contents', [b'not sqlite', None])
def test_hint_incompatible_ledger(tmp_path, monkeypatch, capsys, contents):
    path = ledger.ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if contents is None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('CREATE TABLE session (session_id TEXT)')
    else:
        path.write_bytes(contents)
    before = path.read_bytes()
    assert run_hint(monkeypatch, capsys) == ''
    assert path.read_bytes() == before


def test_cli_filters_sort_width_and_real_repo(tmp_path, monkeypatch, capsys):
    from test_ledger import init_repo
    repo = init_repo(tmp_path / 'repo')
    with closing(ledger.open_ledger()) as conn:
        frequent = seed(conn, 'one', repo=repo)
        seed(conn, 'two', repo=repo)
        rare = seed(conn, 'rare', text='rarer error', repo=repo)
        seed(conn, 'old', text='old error', ts='2000-01-01T00:00:00Z', repo=repo)
    assert cli.main(['friction', '--repo', str(repo), '--days', '36500']) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].startswith(frequent)
    assert rare in '\n'.join(lines)
    assert cli.main(['friction', '--category', 'guard']) == 0
    assert len(capsys.readouterr().out.splitlines()) == 1
    assert cli.main(['friction', '--repo', str(tmp_path / 'missing')]) == 0
    assert capsys.readouterr().out == ''
    import shutil
    monkeypatch.setattr(cli.shutil, 'get_terminal_size', lambda *a: shutil.os.terminal_size((80, 24)))
    assert cli.main(['friction', '--all']) == 0
    assert all(len(line) <= 80 for line in capsys.readouterr().out.splitlines())


def test_hint_shell_log_fallback(tmp_path):
    populate()
    bad = tmp_path / 'not-directory'
    bad.write_text('file')
    result = subprocess.run(['bash', str(Path(hint.__file__).with_suffix('.sh'))],
                            input=json.dumps(dict(session_id='fallback', tool_name='Bash', error='error: failed')),
                            text=True, capture_output=True,
                            env=dict(os.environ, SESSION_DIARY_LOG=str(bad / 'log')), timeout=2)
    assert result.returncode == 0
    assert json.loads(result.stdout)['hookSpecificOutput']['hookEventName'] == 'PostToolUseFailure'


@pytest.mark.parametrize('text', [
    'error --token "first second"',
    'error --token="first second"',
    'error -t "first second"',
    'error -H "Authorization: Bearer first second"',
    'error -H "PRIVATE-TOKEN: first second"',
    "error doesn't work --token \"first second\"",
    'error --token "first second',
])
def test_quoted_multitoken_secrets(text):
    stored = json.dumps(extract.error_signature(text, 'Bash'))
    assert 'first' not in stored and 'second' not in stored


@pytest.mark.parametrize('text', [
    'error: x:/home/alice/repo/file missing',
    'error: x:"/home/alice/repo with spaces/file" missing',
    "error: x:'~/repo with spaces/file' missing",
])
def test_paths_after_colon_and_quoted_spaces(text):
    assert extract.error_signature(text, 'Bash')['sig_text'] == 'error: x:<path> missing'


def test_recovery_preserves_quoting_and_operators(tmp_path):
    import shlex
    command = 'cd "sub dir" && git -c "key=value with spaces" status --token "first second"'
    event = errors(tmp_path, pair('a', command=command + ' --bad', error='error: failed') + pair('b', command=command))[0]
    recovery = event['recovery']['command']
    assert shlex.split(recovery) == ['cd', 'sub dir', '&&', 'git', '-c', 'key=value with spaces', 'status', '--token', '***']
    assert ' && ' in recovery
    assert 'first' not in recovery and 'second' not in recovery
    assert extract.redact_command('git status\ngit diff') == 'git status ; git diff'


def test_redacted_command_preserves_environment_assignment(tmp_path):
    command = 'X="a b" python3 -c \'import os; print(os.environ["X"])\''
    safe = extract.redact_command(command)
    assert safe.startswith("X='a b' python3 ")
    result = subprocess.run(['bash', '-c', safe], cwd=tmp_path, text=True, capture_output=True, timeout=2)
    assert result.returncode == 0 and result.stdout == 'a b\n'


@pytest.mark.parametrize('candidate,recovers', [
    ('git alpha delta echo', True),  # intersection 2, union 5: exactly 0.4
    ('git alpha delta echo foxtrot', False),
    ('git completely unrelated', False),
    ('other alpha bravo', False),
])
def test_jaccard_boundary(tmp_path, candidate, recovers):
    event = errors(tmp_path, pair('a', command='git alpha bravo', error='error')
                   + pair('b', command=candidate))[0]
    assert (event['recovery'] is not None) == recovers
    assert extract.RECOVERY_JACCARD_THRESHOLD == 0.4


def test_cross_tool_file_recovery_and_no_json(tmp_path, capsys):
    failed = pair('a', tool='Edit', command='/tmp/file', error='File has not been read yet')
    failed[0]['message']['content'][0]['input']['new_string'] = 'private payload'
    records = failed + pair('b', tool='Read', command='/tmp/file') + pair('c', tool='Edit', command='/tmp/file')
    event = errors(tmp_path, records)[0]
    assert event['recovery']['tool'] == 'Read'
    assert event['recovery']['command'] == 'Read /tmp/file'
    assert event['command'] == 'Edit /tmp/file'
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, {'session': {}, 'events': [event]}, 'files.jsonl')
    assert cli.main(['friction', '--all']) == 0
    assert cli.main(['friction', 'show', event['ref']]) == 0
    output = capsys.readouterr().out
    assert 'Read /tmp/file' in output and 'private payload' not in output and '{' not in output


@pytest.mark.parametrize('later', [
    pair('b', tool='Read', command='/tmp/other'),
    pair('b', tool='Read', command='/tmp/file', error='still failed'),
    pair('b', tool='Bash', command='cat /tmp/file'),
])
def test_file_no_recovery(tmp_path, later):
    assert errors(tmp_path, pair('a', tool='Edit', command='/tmp/file', error='error') + later)[0]['recovery'] is None


def test_no_file_path_no_recovery(tmp_path):
    records = pair('a', tool='WebFetch', error='error') + pair('b', tool='WebFetch')
    for record in records:
        if record['type'] == 'assistant':
            record['message']['content'][0]['input'] = {'url': 'https://example.test'}
    assert errors(tmp_path, records)[0]['recovery'] is None


def test_notes_cli_filters_export_and_validation(tmp_path, capsys):
    sig = populate(n=2, note=None, recovery=False)
    other = populate(n=1, note=None, text='other failure')
    assert cli.main(['friction', 'note', sig, 'x' * 300]) == 0
    capsys.readouterr()
    with closing(ledger.open_ledger()) as conn:
        assert ledger.friction_detail(conn, sig)['note'] == 'x' * 300
        assert ledger.hint_for(conn, sig, 'current')['sessions'] == 2
        seed(conn, 'earlier0')
        assert ledger.friction_detail(conn, sig)['note'] == 'x' * 300
    assert cli.main(['friction', '--noted']) == 0
    output = capsys.readouterr().out
    assert sig in output and other not in output and '*' in output and 'note:' in output
    assert cli.main(['friction', 'export']) == 0
    items = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert set(items[0]) == {'sig_id', 'category', 'sessions', 'count', 'text', 'note'}
    assert next(i for i in items if i['sig_id'] == sig)['note'] == 'x' * 300
    for value in ('x' * 301, '', '   '):
        with pytest.raises(SystemExit) as exc:
            cli.main(['friction', 'note', sig, value])
        assert exc.value.code == 2
        capsys.readouterr()
    assert cli.main(['friction', 'note', sig, '--clear']) == 0
    capsys.readouterr()
    assert cli.main(['friction', '--noted']) == 0
    assert sig not in capsys.readouterr().out
    with closing(ledger.open_ledger()) as conn:
        assert ledger.hint_for(conn, sig, 'current') is None
    with pytest.raises(SystemExit):
        cli.main(['friction', 'note', 'unknown', 'note'])


def test_hint_note_without_recovery_two_earlier_sessions(tmp_path, monkeypatch, capsys):
    sig = populate(n=2, recovery=False, note='Use Read first.')
    with closing(ledger.open_ledger()) as conn:
        seed(conn, 'current', recovery=False)
    result = json.loads(run_hint(monkeypatch, capsys))
    assert result['hookSpecificOutput']['additionalContext'] == 'Diary (seen in 2 earlier sessions): Use Read first.'
    assert run_hint(monkeypatch, capsys) == ''


def test_previous_round_migration(tmp_path):
    path = tmp_path / 'previous.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('''CREATE TABLE signature (sig_id TEXT PRIMARY KEY, text TEXT, category TEXT,
                     first_ts TEXT, last_ts TEXT, muted INTEGER DEFAULT 0)''')
        conn.execute("INSERT INTO signature VALUES ('old', 'old error', 'harness', '2026', '2026', 1)")
        conn.execute('''CREATE TABLE event (session_id TEXT NOT NULL, ts TEXT NOT NULL DEFAULT '',
                     kind TEXT NOT NULL, repo_key TEXT, cwd TEXT, branch TEXT, ref TEXT NOT NULL DEFAULT '',
                     detail TEXT NOT NULL DEFAULT '', ok INTEGER, command TEXT NOT NULL DEFAULT '',
                     UNIQUE(session_id, ts, kind, ref, detail))''')
        conn.execute("INSERT INTO event VALUES ('s', '2026', 'tool_error', NULL, '', '', 'old', 'old error', 0, '')")
        conn.execute('''CREATE TABLE recovery (sig_id TEXT, session_id TEXT, ts TEXT, tool TEXT,
                     command TEXT, UNIQUE(sig_id, session_id, ts))''')
        conn.execute('INSERT INTO recovery VALUES (?, ?, ?, ?, ?)',
                     ('old', 's', '2026', 'Read', json.dumps({'file_path': '/tmp/x', 'content': 'private'})))
        conn.commit()
    for _ in range(2):
        with closing(ledger.open_ledger(path)) as conn:
            item = ledger.friction_detail(conn, 'old')
            assert item['muted'] == 1
            assert item['occurrences'] == []
            assert item['recoveries'] == []
            assert conn.execute('SELECT rebuild FROM friction_schema').fetchone()[0] == 1
            assert conn.execute('SELECT count(*) FROM friction_annotation').fetchone()[0] == 1


def test_full_signature_and_word_boundary_report(tmp_path, monkeypatch, capsys):
    text = 'error: ' + 'meaningfulword ' * 30
    sig = populate(n=1, text=text, note=None)
    normalized = extract.error_signature(text, 'Bash')['sig_text']
    assert len(normalized) > 140
    assert cli.main(['friction', 'show', sig]) == 0
    assert normalized in capsys.readouterr().out
    assert cli.main(['friction']) == 0
    row = capsys.readouterr().out.splitlines()[1]
    assert row.endswith('...')
    assert row[:-3].split()[-1] == 'meaningfulword'


def test_file_recovery_five_call_boundary_and_first_success(tmp_path):
    failed = pair('a', tool='Edit', command='/tmp/x', error='not read yet')
    middle = sum((pair(str(i), tool='Read', command='/tmp/other') for i in range(4)), [])
    read = pair('read', tool='Read', command='/tmp/x')
    read[0]['message']['content'][0]['input']['unused'] = 'never stored'
    event = errors(tmp_path, failed + middle + read + pair('edit', tool='Edit', command='/tmp/x'))[0]
    assert event['recovery']['command'] == 'Read /tmp/x'
    assert 'never stored' not in json.dumps(event)
    assert errors(tmp_path, failed + middle + pair('extra') + read)[0]['recovery'] is None


def test_note_precedence_in_show_and_report(tmp_path, capsys):
    sig = populate(n=2, note='Use Read first.')
    assert cli.main(['friction']) == 0
    assert cli.main(['friction', 'show', sig]) == 0
    output = capsys.readouterr().out
    assert output.count('note: Use Read first.') == 2
    assert 'next similar success:' not in output
    with closing(ledger.open_ledger()) as conn:
        ledger.set_note(conn, sig, None)
    assert cli.main(['friction']) == 0
    assert 'next similar success: git status' in capsys.readouterr().out


def test_note_cli_real_process(tmp_path):
    sig = populate(n=2, note=None, recovery=False)
    script = str(Path(cli.__file__).with_name('diary'))
    def run(*args):
        result = subprocess.run(['bash', script, 'friction', *args], cwd=tmp_path,
                                text=True, capture_output=True, timeout=3)
        assert result.returncode == 0, result.stderr
        return result.stdout
    assert 'note set' in run('note', sig, 'Read before editing.')
    exported = json.loads(run('--noted', 'export'))
    assert exported['sig_id'] == sig and exported['note'] == 'Read before editing.'
    assert 'note cleared' in run('note', sig, '--clear')
    assert run('--noted', 'export') == ''


@pytest.mark.parametrize("output", [
    "const fault = (message, code = INVALID_PRESET, status = 400) => Object.assign(new Error(message), { code, status });",
    "!function(t,e){throw new ReferenceError(x)}" + "x" * 2600,
    "12:const usage = 'Usage: tool direct'",
    "#items => $errors,",
    "116:| later | Spec questions: unknown answer settings",
    "harness/lib/media.mjs:88:  checked(await probe(file), 'probe failed')",
    "41:Updated demo-site to example/lib 1.2 and fixed the failed test",
    "x" * 2001 + " error",
])
def test_signature_skips_program_text(output):
    assert extract.error_signature("Exit code 1\n" + output, "Bash") is None
    picked = extract.error_signature("Exit code 1\n" + output + "\nerror: real cause", "Bash")
    assert picked["sig_text"] == "error: real cause"


@pytest.mark.parametrize("line", [
    "src/app.py:12: error: Incompatible types",
    "main.c:3:5: error: expected ';'",
    "10:22:33 FAILED locator.click: Timeout 5000ms exceeded",
    "run.sh:4: command not found: frobnicate",
    "(eval):1: == not found",
    "ValueError: not enough values to unpack",
    "ls: cannot access 'x': No such file or directory",
    "app.rb:3:in `<main>': undefined method `foo' for nil:NilClass (NoMethodError)",
    "deploy.zsh:12: parse error near `)'",
    "deploy.zsh:5: = not found",
    "./run.sh:4: unknown option: --x",
    "tests/a.py:12: Failed: DID NOT RAISE",
    "x.php:12: Uncaught TypeError: foo",
    "Makefile.am:12: recipe for target all failed",
    "notes.txt:3: errors found",
    "Error: config {a => 1} invalid",
    "NoMethodError: undefined method x for {:a=>1}",
    "PHP Fatal error: Uncaught array ( 'a' => 1 )",
])
def test_signature_keeps_real_errors(line):
    assert extract.error_signature("Exit code 1\n" + line, "Bash") is not None


def test_signature_keeps_long_real_error():
    line = "Failed to execute command `cd /var/www/html && " + "vendor/bin/phpunit --filter X " * 20 + "`: exit status 1"
    assert 500 < len(line) < 2000
    assert extract.error_signature("Exit code 1\n" + line, "Bash") is not None
