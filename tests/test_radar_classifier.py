"""Public CLI formats, repository selection and action-specific refusals."""
import datetime as dt
import hashlib
import json
import time
from contextlib import closing

import pytest

import cli
import extract
import hint
import ledger
import radar
from test_cli import run_cli
from test_friction import pair
from test_extract import _write
from test_ledger import evidence, init_repo


def test_radar_json_contract(tmp_path, monkeypatch, capsys):
    now = dt.datetime.now(dt.timezone.utc)
    def item(key, stamp):
        return dict(id=key, repo_name='café', repo_path='/home/you/repo',
                    repo_key='key', branch='main', kind='uncommitted', text='été',
                    last_ts=stamp, session_id='session', fingerprint='private')
    items = [item('old', (now - dt.timedelta(days=40)).isoformat()),
             item('new', (now - dt.timedelta(days=2)).isoformat()), item('unknown', '')]
    monkeypatch.setattr(radar, 'refresh_cache', lambda *args: items)
    for flags, expected in [([], ['new']), (['--days', '60'], ['new', 'old']),
                            (['--all'], ['new', 'old', 'unknown'])]:
        assert cli.main(['radar', '--json', *flags]) == 0
        output = capsys.readouterr()
        rows = json.loads(output.out)
        assert [r['id'] for r in rows] == expected
        assert 'café' in output.out and '\\u00e9' not in output.out
        for row in rows:
            assert set(row) == {'id', 'repo_name', 'repo_path', 'branch', 'kind',
                                'text', 'last_ts', 'age_days', 'session_id'}
            assert row['age_days'] == {'new': 2, 'old': 40, 'unknown': None}[row['id']]
            assert row['last_ts'] == next(i['last_ts'] for i in items if i['id'] == row['id'])
        assert cli.main(['radar', *flags]) == 0
        table = capsys.readouterr().out
        assert [line.split()[0] for line in table.splitlines() if 'session session' in line] == expected
    monkeypatch.setattr(radar, 'refresh_cache', lambda *args: [])
    assert cli.main(['radar', '--json']) == 0
    assert capsys.readouterr().out == '[]\n'


@pytest.mark.parametrize('command', ['radar', 'friction'])
def test_repo_name_selection(tmp_path, monkeypatch, command):
    (tmp_path / 'one').mkdir()
    (tmp_path / 'two').mkdir()
    repo = init_repo(tmp_path / 'one' / 'unique-repo')
    data = evidence(repo)
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, data, 'session.jsonl')
        path = _write(tmp_path / 'failed.jsonl', pair('call', error='error: failed', cwd=str(repo)))
        ledger.ingest(conn, extract.extract(path), path)
    monkeypatch.chdir(tmp_path)
    flags = ['--all'] + (['--json'] if command == 'radar' else ['export'])
    named = run_cli(command, '--repo', repo.name, *flags)
    absolute = run_cli(command, '--repo', repo, *flags)
    assert named.returncode == absolute.returncode == 0, named.stderr
    assert named.stdout.strip() not in ('', '[]')
    assert named.stdout == absolute.stdout
    relative = run_cli(command, '--repo', 'one/unique-repo', *flags)
    assert relative.stdout == absolute.stdout
    missing = run_cli(command, '--repo', 'missing-repo', *flags)
    assert missing.returncode == 2
    assert 'no known repo named missing-repo' in missing.stderr
    second = init_repo(tmp_path / 'two' / repo.name)
    with closing(ledger.open_ledger()) as conn:
        ledger.ingest(conn, evidence(second), 'second.jsonl')
    ambiguous = run_cli(command, '--repo', repo.name, *flags)
    assert ambiguous.returncode == 2
    assert str(repo) in ambiguous.stderr and str(second) in ambiguous.stderr
    # Existing paths take precedence over ambiguous ledger names.
    monkeypatch.chdir(repo.parent)
    assert run_cli(command, '--repo', repo.name, *flags).stdout == absolute.stdout


REFUSAL = ('Permission for this action was denied by the Claude Code auto mode '
           'classifier. Reason: [Destructive or Unwanted Actions]')


@pytest.mark.parametrize('command,label', [
    ('git add . && git commit -m test && git push', 'git push'),
    ('git commit --amend -m test', 'git history rewrite'),
    ('git commit --author="Example <test@example.test>"', 'git history rewrite'),
    ('git rebase main', 'git history rewrite'),
    ('git reset --hard HEAD', 'git history rewrite'),
    ('git filter-branch main', 'git history rewrite'),
    ('git filter-repo --force', 'git history rewrite'),
    ('rm file; git commit -m test', 'git commit'),
    ('ssh example-host true; crontab -l', 'crontab'),
    ('scp file example-host:/tmp/file', 'remote shell'),
    ('rsync -a ./ example-host:/tmp/files', 'remote shell'),
    ('ssh example-host true', 'remote shell'),
    ('rsync -a source dest', 'rsync source'),
    ('rsync source --exclude=foo:bar dest', 'rsync source'),
    ('rsync source --exclude foo:bar dest', 'rsync source'),
    ('chmod 600 file; rm file', 'rm'),
    ('chown root file', 'chmod/chown'),
    ('chmod 600 file', 'chmod/chown'),
    ('git add .', 'git add'),
    ('env X=y git -C repo add .; echo done', 'git add'),
    ('echo "git push"; git commit -m "git push"', 'git commit'),
    ('cat <<EOF\ngit push\nEOF\ngit add .', 'cat'),
    ('git push origin main | cat', 'git push'),
    ('echo done | git push origin main', 'git push'),
    ('git commit -m "--amend"', 'git commit'),
    ('git commit -am "--amend"', 'git commit'),
    ('git reset -- --hard', 'git reset'),
    ('ssh -V', 'ssh'),
    ('ssh -G example-host', 'ssh example-host'),
])
def test_classifier_action(command, label):
    for message in [REFUSAL, 'built-in Claude Code safety check. Reason: [Destructive or Unwanted Actions]']:
        sig = extract.error_signature(message, 'Bash', {'command': command})
        expected = f'classifier: {label} [Destructive or Unwanted Actions]'
        assert sig['category'] == 'classifier'
        assert sig['sig_text'] == expected
        assert sig['sig_id'] == hashlib.sha1(expected.encode()).hexdigest()[:8]


def test_guard_ids_unchanged():
    for message, sig_id in [('PreToolUse hook error: refused', '8fd9f164'),
                            ('This session is isolated in the worktree /tmp/work', '04f1d8cd')]:
        sig = extract.error_signature(message, 'Bash')
        assert sig['sig_id'] == sig_id and sig['category'] == 'guard'


def test_guard_annotations_with_shared_prefix(tmp_path):
    prefix = 'PreToolUse hook error: ' + 'rule ' * 35
    with closing(ledger.open_ledger()) as conn:
        for suffix in ['alpha', 'beta']:
            path = _write(tmp_path / (suffix + '.jsonl'), pair('call', error=prefix + suffix))
            data = extract.extract(path)
            ledger.ingest(conn, data, path)
            sig_id = data['events'][0]['ref']
            ledger.set_note(conn, sig_id, suffix)
            ledger.set_muted(conn, sig_id, True)
        conn.execute('UPDATE friction_schema SET version=2')
        conn.commit()
    with closing(ledger.open_ledger()) as conn:
        for suffix in ['alpha', 'beta']:
            path = tmp_path / (suffix + '.jsonl')
            ledger.ingest(conn, extract.extract(path), path)
        ledger.finish_friction_rebuild(conn)
        rows = ledger.friction(conn, days=None)
        assert {r['note'] for r in rows} == {'alpha', 'beta'}
        assert all(r['muted'] for r in rows)
        assert conn.execute('SELECT count(*) FROM friction_annotation').fetchone()[0] == 0


@pytest.mark.parametrize('tool,command,label', [
    ('Bash', 'git add . && git commit -m test && git push', 'git push'),
    ('mcp__server__save_item', '/home/you/file', 'mcp__server__save_item'),
])
def test_classifier_transcript_note_never_becomes_hint(tmp_path, tool, command, label):
    for index in range(2):
        path = _write(tmp_path / f'earlier{index}.jsonl', pair('call', tool, command, REFUSAL))
        data = extract.extract(path)
        event = next(e for e in data['events'] if e['kind'] == 'tool_error')
        assert event['sig_text'] == f'classifier: {label} [Destructive or Unwanted Actions]'
        with closing(ledger.open_ledger()) as conn:
            ledger.ingest(conn, data, path)
            ledger.set_note(conn, event['ref'], 'Ask first.')
    text = hint.context(dict(session_id='current', tool_name=tool, error=REFUSAL,
                             tool_input={'command': command}), time.monotonic() + 2)
    assert text is None


def test_v2_rebuild_annotations(tmp_path, capsys):
    projects = tmp_path / 'projects'
    project = projects / 'example'
    project.mkdir(parents=True)
    messages = ['PreToolUse hook error: refused',
                'This session is isolated in the worktree /tmp/work', REFUSAL,
                'auto mode classifier [Destructive or Unwanted Actions]']
    with closing(ledger.open_ledger()) as conn:
        for index, message in enumerate(messages):
            path = _write(project / f'session{index}.jsonl', pair('call', command='git push', error=message))
            # Seed the exact version-2 classifier signature, which was a guard.
            sig = extract.error_signature(message, 'Bash')
            text = message if index >= 2 else sig['sig_text']
            old_id = hashlib.sha1(text.encode()).hexdigest()[:8]
            conn.execute('INSERT INTO signature VALUES (?, ?, ?, ?, ?, ?, ?)',
                         (old_id, text, 'guard', '2026', '2026', 1, 'remember'))
        conn.execute('UPDATE friction_schema SET version=2')
        conn.commit()
    with closing(ledger.open_ledger()) as conn:
        assert conn.execute('SELECT version, rebuild FROM friction_schema').fetchone()[:] == (3, 1)
        assert 'run diary backfill' in capsys.readouterr().err
        assert cli.backfill(conn, projects, tmp_path / 'archive')['errors'] == 0
        for sig_id in ['8fd9f164', '04f1d8cd']:
            row = ledger.friction_detail(conn, sig_id)
            assert row['note'] == 'remember' and row['muted'] == 1
        new = next(r for r in ledger.friction(conn, days=None) if r['category'] == 'classifier')
        assert new['note'] is None and new['muted'] == 0
        assert conn.execute('SELECT count(*) FROM friction_annotation').fetchone()[0] == 2
    assert cli.main(['friction', '--all', '--category', 'classifier']) == 0
    output = capsys.readouterr()
    assert '2 annotations' in output.err and 'could not be reattached' in output.err
    assert 'classifier' in output.out
