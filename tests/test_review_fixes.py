"""Regressions for classifier signatures, selective upgrades and remote replay."""

import hashlib
import json
import os
from contextlib import closing

import pytest

import cli
import extract
import ledger
from test_extract import _write
from test_friction import pair
from test_ledger import evidence, init_repo


REFUSAL = ('Permission for this action was denied by the Claude Code auto mode '
           'classifier. Reason: [Destructive or Unwanted Actions].')


@pytest.mark.parametrize('message,expected', [
    ('Exit code 1\nFAILED tests/test_example.py - auto mode classifier failed',
     'FAILED tests/test_example.py - auto mode classifier failed'),
    ('Exit code 1\nbuilt-in Claude Code safety check denied this action',
     'built-in Claude Code safety check denied this action'),
])
def test_classifier_mentions_in_cli_output(message, expected):
    sig = extract.error_signature(message, 'Bash', {'command': 'python3 -m pytest'})
    assert sig['category'] == 'cli'
    assert sig['sig_text'] == expected
    assert sig['sig_id'] == hashlib.sha1(expected.encode()).hexdigest()[:8]


def test_classifier_mention_in_other_text():
    sig = extract.error_signature('Example failure mentions auto mode classifier', 'Read')
    assert sig['category'] == 'other'


@pytest.mark.parametrize('command,label', [
    ('timeout 90 git push', 'git push'),
    ('timeout --signal TERM -k 5 90 git push', 'git push'),
    ('sudo rm -rf x', 'rm'),
    ('sudo -u root nohup command exec time nice -n 10 env X=y git push', 'git push'),
    ('xargs -n 1 -I {} git push', 'git push'),
    ('xargs -rn 1 git push', 'git push'),
    ('timeout -vk 5 90 git push', 'git push'),
    ('bash -c "git add . && git push"', 'git push'),
    ("sh -c 'git add .; zsh -c \"git push\"'", 'git push'),
    ('for f in *; do rm $f; done', 'rm'),
    ('if true; then git push; fi', 'git push'),
    ('while true; do rm x; done', 'rm'),
    ('echo $(git push)', 'git push'),
    ('echo "$(git push)"', 'git push'),
    ('echo `git push`', 'git push'),
    ('echo "$(echo $(git push))"', 'git push'),
    ("echo '$(git push)'", 'echo $(git push)'),
    ('echo done # $(git push)', 'echo done'),
    ('scp -P 22 a host:b', 'remote shell'),
    ('scp -P 22 a b', 'scp a'),
    ('ssh -G -p 22 -i key -o Option=yes -l user -F config -J jump example-host',
     'ssh example-host'),
    ('curl -A agent -H header -d data -o output -X POST -u user https://example.test',
     'curl https://example.test'),
    ('git -C /home/you/repo -c x=y add .', 'git add'),
    ('git --config-env foo=BAR push', 'git push'),
    ('kill 93989', 'kill <n>'),
    ('python3 /home/you/x/close_123.py', 'python<n> <path>'),
    ('python3 "/home/you/a directory/file.py"', 'python<n> <path>'),
    ('echo abc1234', 'echo <sha>'),
    ('echo ' + 'x' * 100, 'echo ' + 'x' * 55),
    ('example-tool --unknown possible-option-value operand', 'example-tool'),
    ('curl --unknown possible-option-value operand', 'curl'),
    ('git --unknown possible-option-value add .', 'git'),
])
def test_classifier_shell_actions(command, label):
    assert extract._classifier_action('Bash', {'command': command}) == label
    sig = extract.error_signature(REFUSAL, 'Bash', {'command': command})
    assert sig['sig_text'] == f'classifier: {label} [Destructive or Unwanted Actions]'


@pytest.mark.parametrize('message,reason', [
    ('built-in Claude Code safety check denied this action.', 'built-in safety check'),
    ('Permission for this command was denied by the built-in Claude Code safety check.',
     'built-in safety check'),
    ('The server-side auto mode classifier judged this action dangerous.', 'server-side'),
    ('The server-side auto mode classifier gave no verdict.', 'no verdict'),
])
def test_classifier_unbracketed_reasons(message, reason):
    sig = extract.error_signature(message, 'Bash', {'command': 'git push'})
    assert sig['category'] == 'classifier'
    assert sig['sig_text'] == f'classifier: git push [{reason}]'


def _seed_error(conn, name, text, category, note=None):
    sig_id = hashlib.sha1(text.encode()).hexdigest()[:8]
    conn.execute('INSERT INTO signature VALUES (?, ?, ?, ?, ?, ?, ?)',
                 (sig_id, text, category, '2026', '2026', int(note is not None), note))
    conn.execute("INSERT INTO event(session_id, ts, kind, ref, detail) VALUES (?, '2026', 'tool_error', ?, 'failure')",
                 (name, sig_id))
    conn.execute('INSERT INTO recovery VALUES (?, ?, ?, ?, ?)',
                 (sig_id, name, '2026', 'Bash', 'true'))
    return sig_id


@pytest.mark.parametrize('classifier_text', [
    'Permission for this action was denied by the Claude Code auto mode classifier [reason]',
    'denied by the Claude Code auto mode classifier [reason]',
    'built-in Claude Code safety check',
    'The server-side auto mode classifier gave no verdict',
])
def test_previous_schema_rebuild_is_selective(tmp_path, capsys, classifier_text):
    path = tmp_path / 'ledger.db'
    with closing(ledger.open_ledger(path)) as conn:
        guard = _seed_error(conn, 'remote-guard', 'PreToolUse hook error: refused', 'guard', 'keep guard')
        normal = _seed_error(conn, 'remote-cli', 'error: failed', 'cli', 'keep cli')
        # A CLI error mentioning the phrase must survive too.
        _seed_error(conn, 'remote-cli-mention', 'error: auto mode classifier failed', 'cli')
        _seed_error(conn, 'remote-hook-mention', 'PreToolUse hook error: auto mode classifier refused', 'guard')
        classified = _seed_error(conn, 'remote-classifier', classifier_text, 'guard', 'ask first')
        untouched = {table: [tuple(r) for r in conn.execute(
            f'SELECT * FROM {table} WHERE ' + ('sig_id' if table != 'event' else 'ref') + ' != ?',
            (classified,))] for table in ('event', 'signature', 'recovery')}
        conn.execute('UPDATE friction_schema SET version=2')
        conn.commit()
    with closing(ledger.open_ledger(path)) as conn:
        assert 'run diary backfill' in capsys.readouterr().err
        for table, rows in untouched.items():
            assert [tuple(r) for r in conn.execute(
                f'SELECT * FROM {table} WHERE ' + ('sig_id' if table != 'event' else 'ref') + ' != ?',
                (classified,))] == rows
        assert {r[0] for r in conn.execute("SELECT ref FROM event WHERE kind='tool_error'")} >= {guard, normal}
        assert not conn.execute('SELECT 1 FROM event WHERE ref=?', (classified,)).fetchone()
        assert not conn.execute('SELECT 1 FROM recovery WHERE sig_id=?', (classified,)).fetchone()
        assert conn.execute('SELECT note FROM friction_annotation WHERE old_id=?', (classified,)).fetchone()[0] == 'ask first'


def test_unattached_notice_once_per_rebuild(tmp_path, capsys):
    with closing(ledger.open_ledger()) as conn:
        _seed_error(conn, 'classifier', REFUSAL, 'guard', 'ask first')
        conn.execute('UPDATE friction_schema SET version=2')
        conn.commit()
    with closing(ledger.open_ledger()) as conn:
        # Retained from a previous upgrade, not part of this rebuild.
        conn.execute('INSERT INTO friction_annotation VALUES (?, ?, ?, ?)',
                     ('older', 'unmatched old error', 'older note', 1))
        conn.commit()
        ledger.finish_friction_rebuild(conn)
    capsys.readouterr()
    for expected in [True, False]:
        assert cli.main(['friction', '--all']) == 0
        output = capsys.readouterr()
        assert ('1 annotations could not be reattached' in output.err) is expected
    with closing(ledger.open_ledger()) as conn:
        assert conn.execute('SELECT count(*) FROM friction_annotation').fetchone()[0] == 2
        # An ordinary subsequent backfill must not count either leftover again.
        ledger.finish_friction_rebuild(conn)
    assert cli.main(['friction', '--all']) == 0
    assert 'could not be reattached' not in capsys.readouterr().err


@pytest.mark.parametrize('prefix', [
    'PreToolUse hook error: auto mode classifier mentioned, ',
    'This session is isolated in the worktree <path>, auto mode classifier mentioned, ',
])
def test_older_rebuild_reattaches_guard_mentioning_classifier(tmp_path, prefix):
    text = prefix + 'rule ' * 35
    old_id = hashlib.sha1(text[:140].encode()).hexdigest()[:8]
    with closing(ledger.open_ledger()) as conn:
        conn.execute('INSERT INTO signature VALUES (?, ?, ?, ?, ?, ?, ?)',
                     (old_id, text, 'guard', '2026', '2026', 1, 'keep note'))
        conn.execute('UPDATE friction_schema SET version=1')
        conn.commit()
    with closing(ledger.open_ledger()) as conn:
        sig = extract.error_signature(text, 'Bash')
        assert sig['category'] == 'guard' and sig['sig_id'] != old_id
        current = _seed_error(conn, 'rebuilt', sig['sig_text'], sig['category'])
        ledger.finish_friction_rebuild(conn)
        assert ledger.friction_detail(conn, current)['note'] == 'keep note'
        assert conn.execute('SELECT count(*) FROM friction_annotation').fetchone()[0] == 0


@pytest.mark.parametrize('root_setting', ['custom', '', None])
def test_archived_remote_session_stays_remote(tmp_path, monkeypatch, root_setting):
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('SESSION_DIARY_HOST', raising=False)
    if root_setting == 'custom':
        root = tmp_path / 'mirror'
        monkeypatch.setenv('SESSION_DIARY_REMOTE_DIR', str(root))
    else:
        root = tmp_path / 'home' / '.local/share/claude-session-diary/remote'
        if root_setting is None:
            monkeypatch.delenv('SESSION_DIARY_REMOTE_DIR', raising=False)
        else:
            monkeypatch.setenv('SESSION_DIARY_REMOTE_DIR', '')
    repo = init_repo(tmp_path / 'repo')
    assert ledger.repo_key(str(repo)) is not None
    projects = tmp_path / 'empty-projects'
    projects.mkdir()
    archives = tmp_path / 'archive'
    archived = _write(tmp_path / 'remote-session.jsonl', pair(
        'call', command='git commit -m test', cwd=str(repo)))
    data = extract.extract(archived)
    with closing(ledger.open_ledger()) as conn:
        monkeypatch.setenv('SESSION_DIARY_HOST', 'example-host')
        ledger.ingest(conn, data, root / 'example-host/project/remote-session.jsonl', remote=True)
        monkeypatch.delenv('SESSION_DIARY_HOST')
        # Replay an archive after the mirror's original path is unavailable.
        from archive import archive
        assert archive(archived, 'remote-session') is not None
        monkeypatch.setattr(ledger, 'repo_key', lambda *a: pytest.fail('resolved remote cwd locally'))
        for _ in range(2):
            assert cli.backfill(conn, projects, archives)['errors'] == 0
        assert conn.execute('SELECT repo_key FROM session').fetchone()[0] is None
        assert all(r[0] is None for r in conn.execute('SELECT repo_key FROM event'))
        assert ledger.repos(conn) == []


def test_backfill_host_preserves_local_archive_repos(tmp_path, monkeypatch, capsys):
    repo = init_repo(tmp_path / 'repo')
    local = _write(tmp_path / 'local.jsonl', pair('local-call', error='error: failed', cwd=str(repo)))
    projects = tmp_path / 'mirror'
    project = projects / 'project'
    project.mkdir(parents=True)
    remote = _write(project / 'remote.jsonl', pair('remote-call', error='error: failed', cwd=str(repo)))
    from archive import archive
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, extract.extract(local), local)
        key = conn.execute('SELECT repo_key FROM session').fetchone()[0]
        assert key is not None
        local_events = [tuple(r) for r in conn.execute('SELECT * FROM event')]
        assert local_events
        assert archive(local, 'local') is not None
        # Also repair any repo links left by a previous import of the mirror.
        ledger.ingest(conn, extract.extract(remote), remote)
    monkeypatch.setenv('SESSION_DIARY_HOST', 'capture-host')
    assert cli.main(['backfill', '--projects', str(projects), '--host', 'example-host']) == 0
    assert json.loads(capsys.readouterr().out)['errors'] == 0
    assert os.environ['SESSION_DIARY_HOST'] == 'capture-host'
    with closing(ledger.open_ledger()) as conn:
        assert conn.execute("SELECT repo_key FROM session WHERE session_id='local'").fetchone()[0] == key
        assert [tuple(r) for r in conn.execute("SELECT * FROM event WHERE session_id='local'")] == local_events
        assert conn.execute("SELECT repo_key FROM session WHERE session_id='remote'").fetchone()[0] is None
        assert all(r[0] is None for r in conn.execute("SELECT repo_key FROM event WHERE session_id='remote'"))


@pytest.mark.parametrize('command', ['[ -f x ] && rm x', 'printf "%s" [0-9]'])
def test_classifier_reason_ignores_command_brackets(command):
    message = (f'Permission for this command was denied by the Claude Code auto mode classifier: '
               f'{command}\nReason: [Destructive or Unwanted Actions]')
    sig = extract.error_signature(message, 'Bash', {'command': command})
    assert sig['sig_text'].endswith(' [Destructive or Unwanted Actions]')
    without_reason = extract.error_signature(message.split('\n')[0], 'Bash', {'command': command})
    assert without_reason['sig_text'].endswith(' [server-side]')


@pytest.mark.parametrize('command', ['$(' * 3000, '"' + '$(' * 2000])
def test_classifier_unclosed_substitutions_do_not_abort_extract(tmp_path, command):
    path = _write(tmp_path / 'nested.jsonl', pair('call', command=command, error=REFUSAL))
    data = extract.extract(path)
    assert len(data['events']) == 1
    assert data['events'][0]['sig_text'] == 'classifier: Bash [Destructive or Unwanted Actions]'


def test_classifier_action_exception_falls_back_to_bash(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError('invalid shell input')
    monkeypatch.setattr(extract, '_classifier_commands', broken)
    path = _write(tmp_path / 'failure.jsonl', pair('call', command='rm x', error=REFUSAL))
    assert extract.extract(path)['events'][0]['sig_text'] == 'classifier: Bash [Destructive or Unwanted Actions]'


@pytest.mark.parametrize('command,label', [
    ('emit() { rm -rf "$1"; }; emit /tmp/x', 'rm'),
    ('emit () { rm -rf "$1"; }; emit /tmp/x', 'rm'),
    ('function emit { rm -rf "$1"; }; emit /tmp/x', 'rm'),
    ('function emit() { rm -rf "$1"; }; emit /tmp/x', 'rm'),
    ('{ git push; }', 'git push'),
    ('case $x in a) rm y;; esac', 'rm'),
    ('case $x in (a|b) rm y;; c) git push;; esac', 'git push'),
    ('case $x in a) echo x;; rm|b) echo y;; esac', 'echo x'),
    ('case $x in a) echo done; echo ")" git push;; esac', 'echo done'),
    ('echo "()" git push', 'echo ()'),
])
def test_classifier_shell_groups_and_branches(command, label):
    assert extract._classifier_action('Bash', {'command': command}) == label


def test_classifier_notes_are_report_only(tmp_path):
    with closing(ledger.open_ledger()) as conn:
        sig_id = _seed_error(conn, 'first', 'classifier: rm [reason]', 'classifier', 'Ask first.')
        conn.execute("INSERT INTO event(session_id, ts, kind, ref) VALUES ('second', '2026', 'tool_error', ?)",
                     (sig_id,))
        assert ledger.hint_for(conn, sig_id, 'current') is None
        assert ledger.friction_detail(conn, sig_id)['note'] == 'Ask first.'


@pytest.mark.parametrize('remote', [True, False])
def test_capture_passes_remote_provenance(tmp_path, monkeypatch, remote):
    import capture
    repo = init_repo(tmp_path / 'repo')
    path = _write(tmp_path / 'captured.jsonl', pair('call', error='error: failed', cwd=str(repo)))
    if remote:
        monkeypatch.setenv('SESSION_DIARY_HOST', 'example-host')
    else:
        monkeypatch.delenv('SESSION_DIARY_HOST', raising=False)
    capture.record_ledger(path, 'captured', 0, path.stat().st_size)
    with closing(ledger.open_ledger()) as conn:
        row = conn.execute('SELECT repo_key FROM session').fetchone()
        assert row is not None
        assert (row[0] is None) is remote
        events = conn.execute('SELECT repo_key FROM event').fetchall()
        assert events and all((r[0] is None) is remote for r in events)
