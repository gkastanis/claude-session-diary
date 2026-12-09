"""Worktree guard note selection and both hook entry points."""
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

import guard_notes
import hint
import ledger
import recall
import worktree_notes


WORKTREE = '/home/you/project/.claude/worktrees/topic/src'


@pytest.fixture(autouse=True)
def log_path(monkeypatch, tmp_path):
    monkeypatch.setenv('SESSION_DIARY_LOG', str(tmp_path / 'capture.jsonl'))
    monkeypatch.setenv('SESSION_DIARY_HINTS', '1')


def seed(sig='a', note='Use the worktree.', sessions=1, category='guard',
         text=guard_notes.PREFIX + ' /home/you/project', muted=0):
    with closing(ledger.open_ledger()) as conn:
        with conn:
            conn.execute('INSERT INTO signature(sig_id, text, category, note, muted) '
                         'VALUES (?, ?, ?, ?, ?)', (sig, text, category, note, muted))
            for i in range(sessions):
                # Two errors per session ensure ordering counts distinct sessions.
                for j in range(2):
                    conn.execute("INSERT INTO event(session_id, ts, kind, ref) "
                                 "VALUES (?, ?, 'tool_error', ?)",
                                 (f'earlier{i}', str(j), sig))


def notes(cwd=WORKTREE):
    return guard_notes.worktree_context(cwd, time.monotonic() + 1)


def invoke(monkeypatch, capsys, event, startup=False, diary_dir=None):
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(event)))
    if startup:
        monkeypatch.setattr(recall, 'resolve_project_slug', lambda cwd: 'project')
        assert recall.main(diary_dir=diary_dir) == 0
    else:
        assert worktree_notes.main() == 0
    return capsys.readouterr().out


@pytest.mark.parametrize('cwd, expected', [
    (WORKTREE, True), ('/home/you/.claude/worktrees/topic', True),
    ('/home/you/project', False), ('/home/you/.claude/worktrees', False),
    ('/home/you/.claude/worktrees-other/topic', False),
    ('/home/you/.claude-other/worktrees/topic', False),
    ('/home/you/.claude/x/worktrees/topic', False),
    ('/home/you/.claude/worktrees/../main', False),
    ('/home/you/.claude/worktrees/topic/../../../main', False),
    (None, False), ('', False),
])
def test_detection(cwd, expected):
    assert guard_notes.is_worktree(cwd) is expected
    if not expected:
        assert notes(cwd) is None


def test_selection_order_and_dedupe():
    seed('b', 'Second.', sessions=2)
    seed('a', 'First.', sessions=2)
    seed('c', 'Most sessions.', sessions=3)
    seed('duplicate', 'First.')
    seed('muted', 'Hidden.', muted=1)
    seed('wrong_category', 'Hidden.', category='harness')
    seed('wrong_text', 'Hidden.', text='Another guard refusal')
    seed('wrong_case', 'Hidden.', text=guard_notes.PREFIX.lower())
    seed('embedded', 'Hidden.', text='prefix ' + guard_notes.PREFIX)
    seed('empty', '')
    seed('null', None)
    seed('blank', '   ')
    assert notes() == guard_notes.HEADER + '\n- Most sessions.\n- First.\n- Second.'


def test_cap_drops_whole_notes():
    for i in range(8):
        seed(str(i), str(i) * 300)
    result = notes()
    assert len(result) <= 1500
    assert result.splitlines() == [guard_notes.HEADER] + [f'- {str(i) * 300}' for i in range(4)]


def test_missing_ledger_does_not_create_file():
    path = ledger.ledger_path()
    assert not path.exists()
    assert notes() is None
    assert not path.exists() and not path.parent.exists()


def test_read_only_and_expired(monkeypatch):
    seed()
    connect = sqlite3.connect
    calls = []

    def checked(database, **kwargs):
        assert database.endswith('?mode=ro') and kwargs['uri'] is True
        conn = connect(database, **kwargs)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE signature SET note='changed'")
        calls.append(database)
        return conn

    monkeypatch.setattr(guard_notes.sqlite3, 'connect', checked)
    assert notes()
    assert len(calls) == 1
    assert guard_notes.worktree_context(WORKTREE, time.monotonic() - 1) is None
    assert len(calls) == 1


@pytest.mark.parametrize('contents', [b'not sqlite', b''])
def test_corrupt_or_unmigrated_ledger(contents):
    path = ledger.ledger_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(contents)
    assert notes() is None


@pytest.mark.parametrize('event', [
    {'cwd': WORKTREE},
    {'cwd': '/home/you/project', 'tool_response': {'worktree_path': WORKTREE}},
    {'tool_response': 'Entered worktree at ' + WORKTREE},
    {'tool_input': {'nested': {'path': WORKTREE}}},
    {'tool_input': WORKTREE},
    {},
])
def test_entry_hook_shape(monkeypatch, capsys, event):
    seed()
    event.update(session_id='entry', tool_name='EnterWorktree')
    output = invoke(monkeypatch, capsys, event)
    assert json.loads(output) == {'hookSpecificOutput': {
        'hookEventName': 'PostToolUse', 'additionalContext': notes()}}


@pytest.mark.parametrize('startup_first', [True, False])
def test_once_across_both_hooks_and_log(tmp_path, monkeypatch, capsys, startup_first):
    seed()
    event = {'cwd': WORKTREE, 'session_id': 'same-session'}
    first = json.loads(invoke(monkeypatch, capsys, event, startup_first, tmp_path))
    assert first['hookSpecificOutput']['additionalContext'] == notes()
    second = invoke(monkeypatch, capsys, event, not startup_first, tmp_path)
    assert not second or 'hookSpecificOutput' not in json.loads(second)
    logs = [json.loads(line) for line in (tmp_path / 'capture.jsonl').read_text().splitlines()]
    assert len(logs) == 1
    assert logs[0] == {**logs[0], 'event': 'worktree_notes_shown',
                       'session_id': 'same-session', 'count': 1,
                       'hook': 'SessionStart' if startup_first else 'PostToolUse'}
    assert json.loads((tmp_path / 'state/hints/same-session.json').read_text()) == ['worktree-notes']
    # A different session is eligible immediately.
    event['session_id'] = 'another-session'
    assert 'hookSpecificOutput' in json.loads(invoke(monkeypatch, capsys, event, True, tmp_path))


def test_recall_outside_and_combined(tmp_path, monkeypatch, capsys):
    seed()
    event = {'cwd': '/home/you/project', 'session_id': 'main'}
    output = json.loads(invoke(monkeypatch, capsys, event, True, tmp_path))
    assert 'hookSpecificOutput' not in output
    (tmp_path / '2026-12-09.md').write_text('## 12:00 — project\nDiary entry.\n')
    monkeypatch.setattr(recall._dt, 'date', type('Today', (recall._dt.date,), {
        'today': classmethod(lambda cls: cls(2026, 12, 9))}))
    deadlines = []

    def radar(cwd, deadline):
        deadlines.append(deadline)
        return 'Radar entry.'

    original = guard_notes.worktree_context

    def lookup(cwd, deadline):
        deadlines.append(deadline)
        return original(cwd, deadline)

    monkeypatch.setattr(recall, 'radar_context', radar)
    monkeypatch.setattr(guard_notes, 'worktree_context', lookup)
    event.update(cwd=WORKTREE, session_id='worktree')
    output = json.loads(invoke(monkeypatch, capsys, event, True, tmp_path))
    text = output['hookSpecificOutput']['additionalContext']
    assert 'Diary entry.' in text and 'Radar entry.' in text and text.endswith(notes())
    assert deadlines[0] == deadlines[1]


@pytest.mark.parametrize('switch', ['SESSION_DIARY_LEDGER', 'SESSION_DIARY_HINTS'])
@pytest.mark.parametrize('startup', [True, False])
def test_switches(tmp_path, monkeypatch, capsys, switch, startup):
    seed()
    monkeypatch.setenv(switch, '0')
    output = invoke(monkeypatch, capsys, {'cwd': WORKTREE, 'session_id': 'off'}, startup, tmp_path)
    assert not output or 'hookSpecificOutput' not in json.loads(output)
    assert not (tmp_path / 'state/hints').exists()


@pytest.mark.parametrize('event', [None, [], {}, {'session_id': '../escape'}])
def test_invalid_events(monkeypatch, capsys, event):
    seed()
    assert invoke(monkeypatch, capsys, event) == ''


@pytest.mark.parametrize('target', ['query', 'claim', 'timeout'])
def test_exceptions_fail_open(monkeypatch, capsys, target):
    seed()

    def fail(*args, **kwargs):
        if target == 'timeout':
            time.sleep(0.3)
        raise RuntimeError('failed')

    if target == 'claim':
        monkeypatch.setattr(hint, '_claim', fail)
    elif target == 'query':
        monkeypatch.setattr(guard_notes.sqlite3, 'connect', fail)
    else:
        monkeypatch.setattr(guard_notes, 'worktree_context', fail)
    assert invoke(monkeypatch, capsys, {'session_id': 'failed'}) == ''


def test_log_failure_does_not_block(monkeypatch, capsys, tmp_path):
    seed()
    monkeypatch.setenv('SESSION_DIARY_LOG', str(tmp_path))
    assert invoke(monkeypatch, capsys, {'session_id': 'bad-log'})


def test_shell_real_process(tmp_path):
    seed()
    event = json.dumps({'session_id': 'shell', 'tool_name': 'EnterWorktree',
                        'cwd': '/home/you/project', 'tool_response': {'path': WORKTREE}})
    result = subprocess.run(['bash', str(Path(worktree_notes.__file__).with_suffix('.sh'))],
                            input=event, text=True, capture_output=True, timeout=3)
    assert result.returncode == 0 and result.stderr == ''
    assert json.loads(result.stdout)['hookSpecificOutput'] == {
        'hookEventName': 'PostToolUse', 'additionalContext': notes()}
    assert json.loads((tmp_path / 'capture.jsonl').read_text())['hook'] == 'PostToolUse'
    result = subprocess.run(['bash', str(Path(worktree_notes.__file__).with_suffix('.sh'))],
                            input='bad json', text=True, capture_output=True, timeout=3)
    assert result.returncode == 0 and result.stdout == ''


def test_expired_before_output_is_not_logged(tmp_path, monkeypatch, capsys):
    seed()
    clock = [0.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    original = worktree_notes.context

    def expire(event, deadline):
        text = original(event, deadline)
        assert text
        clock[0] = deadline + 1
        return text

    monkeypatch.setattr(worktree_notes, 'context', expire)
    assert invoke(monkeypatch, capsys, {'session_id': 'expired'}) == ''
    assert not (tmp_path / 'capture.jsonl').exists()


def test_progress_handler_interrupts_query(monkeypatch):
    seed()
    connect = sqlite3.connect
    clock = [0.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])

    class SlowConnection(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            clock[0] = 2.0
            # A real SQLite VM operation exceeds the progress-handler interval.
            super().execute('WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL '
                            'SELECT x+1 FROM n WHERE x<10000) SELECT sum(x) FROM n')
            return super().execute(*args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', lambda *args, **kwargs:
                        connect(*args, factory=SlowConnection, **kwargs))
    assert guard_notes.worktree_context(WORKTREE, 1.0) is None


def test_compaction_shows_notes_again(tmp_path, monkeypatch, capsys):
    seed()
    event = {'cwd': WORKTREE, 'session_id': 'long-session', 'source': 'startup'}
    assert 'hookSpecificOutput' in json.loads(invoke(monkeypatch, capsys, event, True, tmp_path))
    event['source'] = 'resume'
    second = json.loads(invoke(monkeypatch, capsys, event, True, tmp_path))
    assert 'hookSpecificOutput' not in second
    event['source'] = 'compact'
    third = json.loads(invoke(monkeypatch, capsys, event, True, tmp_path))
    assert third['hookSpecificOutput']['additionalContext'] == notes()


def test_recall_survives_broken_guard_notes(tmp_path, monkeypatch, capsys):
    seed()
    monkeypatch.setitem(sys.modules, 'guard_notes', None)  # import now raises
    monkeypatch.setattr(recall, 'radar_context', lambda cwd, deadline: 'Radar entry.')
    event = {'cwd': WORKTREE, 'session_id': 'broken'}
    output = json.loads(invoke(monkeypatch, capsys, event, True, tmp_path))
    assert output['hookSpecificOutput']['additionalContext'] == 'Radar entry.'


def test_pruned_claim_removes_its_lock(tmp_path, monkeypatch):
    import os
    state = tmp_path / 'state'
    monkeypatch.setenv('SESSION_DIARY_STATE_DIR', str(state))
    assert hint._claim('old-session', 'x', time.monotonic() + 1)
    old = time.time() - 8 * 86400
    for suffix in ('.json', '.lock'):
        os.utime(state / 'hints' / f'old-session{suffix}', (old, old))
    assert hint._claim('new-session', 'x', time.monotonic() + 1)
    assert not (state / 'hints' / 'old-session.json').exists()
    assert not (state / 'hints' / 'old-session.lock').exists()
