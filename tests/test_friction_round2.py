"""Second-round regressions for the friction ledger."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import time
from contextlib import closing

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import extract
import ledger
import hint
import cli
from test_friction import pair, errors, seed


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('SESSION_DIARY_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('SESSION_DIARY_LEDGER_DB', str(tmp_path / 'state' / 'ledger.db'))
    monkeypatch.setenv('SESSION_DIARY_ARCHIVE_DIR', str(tmp_path / 'archive'))
    monkeypatch.setattr(ledger, 'repo_key', lambda cwd: None)


@pytest.mark.parametrize('command,secret', [
    ('ANTHROPIC_API_KEY=sk-ant-api03-ABC cmd', 'sk-ant-api03-ABC'),
    ('export GITHUB_TOKEN=ghp_ABCD', 'ghp_ABCD'),
    ('MY_SECRET="private value" cmd', 'private value'),
    ("curl -H 'X-Api-Key: private-value'", 'private-value'),
    ("curl -H 'Other-Token: private-value'", 'private-value'),
    ("curl -H 'Authorization: Bearer private-value'", 'private-value'),
    ("curl -H 'Cookie: session=private-value; extra=other'", 'private-value'),
    ('mysql -pS3cret', 'S3cret'),
    ('docker login -p S3cret', 'S3cret'),
    ('psql -p S3cret', 'S3cret'),
    ('sshpass -p S3cret ssh host', 'S3cret'),
    *[(f'cmd {flag} private-value', 'private-value') for flag in
      ('--password','--passwd','--api-key','--apikey','--secret','--token','--auth')],
    *[(f'cmd {flag}=private-value', 'private-value') for flag in
      ('--password','--passwd','--api-key','--apikey','--secret','--token','--auth')],
    *[(f'Invalid API key {token}', token) for token in
      ('sk-ant-api03-ABC','sk-ABCD','ghp_ABCD','gho_ABCD','ghs_ABCD',
       'github_pat_ABCD','glpat-ABCD','xoxa-ABCD','xoxb-ABCD','xoxp-ABCD',
       'xoxr-ABCD','AKIA1234567890ABCDEF','eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.ABCD')],
])
def test_private_fields(tmp_path, command, secret):
    assert secret not in extract.redact_command(command)
    assert secret not in extract.redact_text(command)
    signature = extract.error_signature('error ' + command, 'Bash')
    assert secret not in json.dumps(signature)
    event = errors(tmp_path, pair('a', command=command, error='error '+command) + pair('b', command=command))[0]
    assert secret not in json.dumps(event)


def test_secret_normalization_before_hash():
    left = extract.error_signature('Invalid API key sk-ant-api03-ABC', 'Bash')
    right = extract.error_signature('Invalid API key sk-ant-api03-XYZ', 'Bash')
    assert left['sig_id'] == right['sig_id']


def test_long_signature_and_cap():
    a, b = [extract.error_signature('error ' + 'common ' * 30 + suffix, 'Bash') for suffix in ('alpha','beta')]
    assert a['sig_id'] != b['sig_id']
    assert len(a['detail']) == 200
    a = extract.error_signature('error '+ 'z'*1500, 'Bash')
    assert len(a['sig_text']) == 1000
    assert a['sig_id'] == hashlib.sha1(a['sig_text'].encode()).hexdigest()[:8]


def test_hook_multiline_path_boundaries():
    a = extract.error_signature('PreToolUse:Bash hook error: [/home/u/hooks/a.sh]:\n\nreason alpha', 'Bash')
    b = extract.error_signature('PreToolUse:Bash hook error: [/other/b.sh]:\nreason beta', 'Bash')
    assert '[<path>]:' in a['sig_text']
    assert 'reason alpha' in a['sig_text']
    assert a['sig_id'] != b['sig_id']
    for boundary in (']', ')', ':', "'", '"'):
        assert boundary in extract.error_signature('error /tmp/file'+boundary+' reason', 'Bash')['sig_text']


def test_summary_and_latest_category():
    assert extract.error_signature('Exit code 1\n  2 errors\n1 warning\nerror: actual', 'Bash')['sig_text'] == 'error: actual'
    assert extract.error_signature('Exit code 1\n2 errors', 'Bash') is None
    with closing(ledger.open_ledger()) as conn:
        sig = seed(conn, 'new', category='cli', ts='2026-11-27T12:00:00Z')
        seed(conn, 'old', category='other', ts='2026-11-26T12:00:00Z')
        assert ledger.friction_detail(conn,sig)['category'] == 'cli'
        seed(conn, 'newer', category='other', ts='2026-11-28T12:00:00Z')
        assert ledger.friction_detail(conn,sig)['category'] == 'other'


def test_indexes():
    with closing(ledger.open_ledger()) as conn:
        assert [r[2] for r in conn.execute('PRAGMA index_info(event_kind_ref)')] == ['kind','ref','ts']
        plan = conn.execute("EXPLAIN QUERY PLAN SELECT detail FROM event WHERE kind='tool_error' AND ref=? ORDER BY ts DESC, rowid DESC LIMIT 1", ('abc',)).fetchall()
        assert any('event_kind_ref' in r[3] for r in plan)
        assert not any('TEMP B-TREE' in r[3] for r in plan)


def legacy_db(path, texts):
    with closing(ledger.open_ledger(path)) as conn:
        conn.execute('DELETE FROM friction_schema')
        for i, text in enumerate(texts):
            sig = hashlib.sha1(text[:140].encode()).hexdigest()[:8]
            conn.execute('INSERT OR REPLACE INTO signature VALUES (?,?,?,?,?,?,?)', (sig,text,'other','2026','2026',1,'remember'))
            conn.execute("INSERT INTO event(session_id,ts,kind,ref,detail,command) VALUES (?,?,'tool_error',?,?,?)", (str(i),'2026',sig,'error', '{"file_path":"/tmp/f","content":"PRIVATE"}'))
            conn.execute('INSERT INTO recovery VALUES (?,?,?,?,?)',(sig,str(i),'2026','Edit','{"content":"PRIVATE"}'))
        conn.commit()


def test_migration_unique_ambiguous_and_privacy(tmp_path, capsys):
    path = tmp_path/'legacy.db'
    prefix = 'error ' + 'shared ' * 25
    legacy_db(path, ['error unique', prefix + 'old'])
    with closing(ledger.open_ledger(path)) as conn:
        assert 'diary backfill' in capsys.readouterr().err
        assert conn.execute("SELECT count(*) FROM event WHERE kind='tool_error'").fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM recovery').fetchone()[0] == 0
        assert 'PRIVATE' not in json.dumps([tuple(r) for r in conn.execute('SELECT * FROM event')])
        assert conn.execute('SELECT rebuild FROM friction_schema').fetchone()[0] == 1
        unique = seed(conn,'unique',text='error unique')
        a = seed(conn,'a',text=prefix+'alpha')
        b = seed(conn,'b',text=prefix+'beta')
        ledger.finish_friction_rebuild(conn)
        assert ledger.friction_detail(conn,unique)['note'] == 'remember'
        assert ledger.friction_detail(conn,unique)['muted'] == 1
        assert ledger.friction_detail(conn,a)['note'] is None
        assert ledger.friction_detail(conn,b)['note'] is None
        assert conn.execute('SELECT count(*) FROM friction_annotation').fetchone()[0] == 1
    with closing(ledger.open_ledger(path)) as conn:
        assert conn.execute("SELECT count(*) FROM event WHERE kind='tool_error'").fetchone()[0] == 3


def test_hint_corrupt_and_atomic(tmp_path, monkeypatch):
    directory = tmp_path/'state'/'hints'; directory.mkdir(parents=True)
    path = directory/'session.json'; path.write_text('{broken')
    assert hint._claim('session','first',time.monotonic()+5)
    assert json.loads(path.read_text()) == ['first']
    original = hint.os.replace
    def interrupt(*args):
        raise TimeoutError('alarm during replace')
    monkeypatch.setattr(hint.os,'replace',interrupt)
    with pytest.raises(TimeoutError):
        hint._claim('session','second',time.monotonic()+5)
    assert json.loads(path.read_text()) == ['first']
    assert not list(directory.glob('.claim-*'))
    monkeypatch.setattr(hint.os,'replace',original)
    assert hint._claim('session','second',time.monotonic()+5)


def test_hint_deadline_after_serialization(tmp_path, monkeypatch):
    monkeypatch.setattr(hint.time,'monotonic',lambda: 0)
    original = hint.json.dumps
    def serialize(value):
        result = original(value)
        monkeypatch.setattr(hint.time,'monotonic',lambda: 100)
        return result
    monkeypatch.setattr(hint.json,'dumps',serialize)
    assert not hint._claim('session','sig',1)
    assert not (tmp_path/'state'/'hints'/'session.json').exists()


@pytest.mark.parametrize('secret', [
    "X-Api-Key: first second", "Cookie: first second", "MY_SECRET='first second'",
    '--password "first second"',
])
def test_malformed_prose_redaction(secret):
    stored = json.dumps(extract.error_signature("error doesn't work " + secret, 'Bash'))
    assert 'first' not in stored and 'second' not in stored


def test_backfill_completion_only_on_success(tmp_path, monkeypatch):
    archive = tmp_path/'archive'; projects = tmp_path/'projects'; projects.mkdir()
    with closing(ledger.open_ledger()) as conn:
        conn.execute('UPDATE friction_schema SET rebuild=1');conn.commit()
        (projects/'p').mkdir(); (projects/'p'/'s.jsonl').write_text('{}\n')
        def fail(path):
            raise OSError('cannot read')
        monkeypatch.setattr(cli, 'extract', fail)
        monkeypatch.setattr(cli.radar, 'refresh_cache', lambda conn: None)
        assert cli.backfill(conn, projects, archive)['errors'] == 1
        assert conn.execute('SELECT rebuild FROM friction_schema').fetchone()[0] == 1


def test_migration_mute_only_and_no_annotation(tmp_path):
    path=tmp_path/'legacy2.db'
    legacy_db(path, ['error muted', 'error unannotated'])
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE signature SET note=NULL WHERE text='error muted'")
        conn.execute("UPDATE signature SET note=NULL,muted=0 WHERE text='error unannotated'")
        conn.commit()
    with closing(ledger.open_ledger(path)) as conn:
        assert conn.execute('SELECT count(*) FROM signature').fetchone()[0] == 1
        sig = seed(conn,'new',text='error muted')
        ledger.finish_friction_rebuild(conn)
        item = ledger.friction_detail(conn, sig)
        assert item['note'] is None and item['muted'] == 1


def test_alarm_during_atomic_write_keeps_valid_state(tmp_path, monkeypatch):
    import signal
    directory=tmp_path/'state'/'hints';directory.mkdir(parents=True)
    path=directory/'alarm.json';path.write_text('["prior"]')
    original=hint.tempfile.NamedTemporaryFile
    class InterruptedWriter:
        def __init__(self, **kwargs):
            self.file=original(**kwargs)
            self.name=self.file.name
        def __enter__(self):
            return self
        def __exit__(self,*args):
            self.file.close()
        def write(self, payload):
            self.file.write(payload[:2]);self.file.flush()
            signal.raise_signal(signal.SIGALRM)
    monkeypatch.setattr(hint.tempfile,'NamedTemporaryFile',InterruptedWriter)
    previous=signal.signal(signal.SIGALRM,hint._expired)
    try:
        with pytest.raises(TimeoutError):
            hint._claim('alarm','next',time.monotonic()+5)
    finally:
        signal.signal(signal.SIGALRM,previous)
    assert json.loads(path.read_text()) == ['prior']
    assert not list(directory.glob('.claim-*'))


def test_stable_lock_rejects_concurrent_claim(tmp_path):
    import fcntl
    directory=tmp_path/'state'/'hints';directory.mkdir(parents=True)
    with (directory/'locked.lock').open('w') as fh:
        fcntl.flock(fh,fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            hint._claim('locked','next',time.monotonic()+5)
    assert not (directory/'locked.json').exists()


def test_migration_preserves_conflicting_new_note(tmp_path):
    path=tmp_path/'conflict.db'
    legacy_db(path,['error unique'])
    with closing(ledger.open_ledger(path)) as conn:
        sig=seed(conn,'new',text='error unique')
        ledger.set_note(conn,sig,'new annotation')
        ledger.finish_friction_rebuild(conn)
        assert ledger.friction_detail(conn,sig)['note'] == 'new annotation'
        assert conn.execute('SELECT note FROM friction_annotation').fetchone()[0] == 'remember'
