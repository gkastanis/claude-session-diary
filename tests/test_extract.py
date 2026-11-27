"""Fixture transcripts only: parsing tool evidence and byte ranges."""
import json

import pytest

from extract import extract


def _record(kind, content, **extra):
    return {"type": kind, "sessionId": "sid", "cwd": "/fixture/project",
            "gitBranch": "main", "timestamp": "2026-11-27T12:00:00Z",
            "entrypoint": "cli", "message": {"content": content}, **extra}


def _pair(command, result="", error=False, **extra):
    return [_record("assistant", [{"type": "tool_use", "name": "Bash", "id": "tool",
                                  "input": {"command": command}}], **extra),
            _record("user", [{"type": "tool_result", "tool_use_id": "tool",
                             "content": result, "is_error": error}], **extra)]


def _write(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


@pytest.mark.parametrize("result", ["[feature abc1234] message", "[feature (root-commit) abc1234] message"])
def test_commit_sha_and_session(tmp_path, result):
    data = extract(_write(tmp_path / "t.jsonl", _pair("git commit -m test", result)))
    assert data["session"] == {"session_id": "t", "cwd": "/fixture/project", "git_branch": "main",
                               "entrypoint": "cli", "first_ts": "2026-11-27T12:00:00Z",
                               "last_ts": "2026-11-27T12:00:00Z"}
    assert data["events"] == [{"ts": "2026-11-27T12:00:00Z", "kind": "commit",
                               "cwd": "/fixture/project", "branch": "feature", "ref": "abc1234",
                               "detail": "git commit -m test", "ok": True}]


def test_compound_cd_and_git_c(tmp_path):
    command = 'cd "../other repo" && git commit -m test; git -C child push origin feature\ngit switch main | cat'
    events = extract(_write(tmp_path / "t.jsonl", _pair(command, "[feature abc1234] msg")))["events"]
    assert [e["kind"] for e in events] == ["commit", "push", "checkout"]
    assert [e["cwd"] for e in events] == ["/fixture/other repo", "/fixture/other repo/child", "/fixture/other repo"]
    assert events[1]["ref"] == "feature"


@pytest.mark.parametrize("command,result,ref", [
    ("git push", "abc..def  feature -> feature", "feature"),
    ("git push -u origin feature", "", "feature"),
    ("git push origin HEAD:feature", "", "feature"),
    ("git push", "", "main"),
])
def test_push_ref(tmp_path, command, result, ref):
    event = extract(_write(tmp_path / "t.jsonl", _pair(command, result)))["events"][0]
    assert event["kind"] == "push" and event["ref"] == ref


@pytest.mark.parametrize("command,kind,ref", [
    ("git checkout -b feature", "branch_create", "feature"),
    ("git switch -c feature", "branch_create", "feature"),
    ("git branch feature", "branch_create", "feature"),
    ("git worktree add ../work -b feature", "branch_create", "feature"),
    ("git worktree add -b feature ../work", "branch_create", "feature"),
    ("git checkout feature", "checkout", "feature"),
    ("git switch feature", "checkout", "feature"),
    ("glab mr create", "mr_create", "https://example.test/repo/-/merge_requests/1"),
    ("gh pr create", "mr_create", "https://example.test/repo/-/merge_requests/1"),
    ("glab mr merge 1", "mr_merge", "https://example.test/repo/-/merge_requests/1"),
    ("gh pr merge 1", "mr_merge", "https://example.test/repo/-/merge_requests/1"),
])
def test_event_kinds(tmp_path, command, kind, ref):
    result = "Created https://example.test/repo/-/merge_requests/1\nprivate result text"
    event = extract(_write(tmp_path / "t.jsonl", _pair(command, result)))["events"][0]
    assert (event["kind"], event["ref"]) == (kind, ref)
    assert "private result" not in json.dumps(event)


@pytest.mark.parametrize("command", ["git checkout -- file.py", "git checkout main -- file.py", "git branch -d old"])
def test_skip_path_checkout_and_branch_delete(tmp_path, command):
    assert extract(_write(tmp_path / "t.jsonl", _pair(command)))["events"] == []


def test_error_result_list_and_detail_limit(tmp_path):
    command = "git commit -m " + "x" * 400
    data = extract(_write(tmp_path / "t.jsonl", _pair(command, [{"type": "text", "text": "failed"}], True)))
    assert data["events"][0]["ok"] is False
    assert len(data["events"][0]["detail"]) == 300
    assert data["events"][0]["ref"] == ""


def test_file_edits_dedup_and_odd_shapes(tmp_path):
    blocks = [{"type": "tool_use", "name": name, "input": {"file_path": "a.py"}}
              for name in ("Edit", "Write", "MultiEdit", "NotebookEdit")]
    records = [None, [], 42, {"message": []}, {"message": {"content": 42}},
               _record("assistant", [None, 42, {"type": "tool_use", "input": []}] + blocks)]
    path = _write(tmp_path / "t.jsonl", records)
    with path.open("a") as fh:
        fh.write("broken json\n")
    events = extract(path)["events"]
    assert len(events) == 1
    assert events[0]["kind"] == "file_edit" and events[0]["ref"] == "a.py"


def test_range_and_last_seen_facts(tmp_path):
    path = _write(tmp_path / "t.jsonl", _pair("git commit -m old", "[main aaaa111] old"))
    start = path.stat().st_size
    with path.open("a") as fh:
        for record in _pair("git commit -m new", "[next bbbb222] new", cwd="/next", gitBranch="next"):
            fh.write(json.dumps(record) + "\n")
    end = path.stat().st_size
    with path.open("a") as fh:
        fh.write(json.dumps(_record("user", "too late", cwd="/late")) + "\n")
    data = extract(path, start, end)
    assert len(data["events"]) == 1 and data["events"][0]["ref"] == "bbbb222"
    assert data["session"]["cwd"] == "/next"
    assert extract(path, start, end - 10)["events"] == []


def test_commit_result_text_blocks_and_ignored_pipe_rhs(tmp_path):
    records = _pair("git commit -m example || echo failure", [
        {"type": "text", "text": "[feature abc1234] example"}, None, {"text": 3}])
    events = extract(_write(tmp_path / "t.jsonl", records))["events"]
    assert len(events) == 1 and events[0]["ref"] == "abc1234"
    assert not extract(_write(tmp_path / "t.jsonl", _pair("echo example | git push")))["events"]


def test_last_seen_session_fields(tmp_path):
    records = _pair("git push", "")
    records.append(_record("system", [], cwd="/later", gitBranch="later", timestamp="2026-11-28T12:00:00Z"))
    data = extract(_write(tmp_path / "t.jsonl", records))
    assert data["session"]["cwd"] == "/later" and data["session"]["git_branch"] == "later"
    assert data["session"]["last_ts"] == "2026-11-28T12:00:00Z"
    assert data["events"][0]["cwd"] == "/fixture/project"
    assert data["events"][0]["branch"] == "main"


@pytest.mark.parametrize("marker", ["'EOF'", "EOF", "-EOF"])
def test_r1_heredoc_commit_no_phantom_push(tmp_path, marker):
    command = 'git add a && git commit -m "$(cat <<' + marker + '\nmsg\n\ngit push origin release\nEOF\n)"'
    events = extract(_write(tmp_path / "t.jsonl", _pair(command, "[v2 abc1234]")) )["events"]
    assert [(e["kind"], e["ref"]) for e in events] == [("commit", "abc1234")]


@pytest.mark.parametrize("tool", ["gh pr", "glab mr", "gh -R x pr", "glab --repo x mr"])
def test_r1_f8_heredoc_create(tmp_path, tool):
    command = tool + ' create --body "$(cat <<\'EOF\'\nbody\ngit push origin release\nEOF\n)"'
    events = extract(_write(tmp_path / "t.jsonl", _pair(command, "https://example.test/1")))["events"]
    assert [(e["kind"], e["ref"]) for e in events] == [("mr_create", "https://example.test/1")]
    records = _pair(command)[:1]
    assert extract(_write(tmp_path / "t.jsonl", records))["events"] == []


def test_r1_quoted_separator_and_pipe(tmp_path):
    command = 'git commit -m "a; b" | git push origin phantom\ngit push origin real'
    events = extract(_write(tmp_path / "t.jsonl", _pair(command, "[v2 abc1234]")))["events"]
    assert [(e["kind"], e["ref"]) for e in events] == [("commit", "abc1234"), ("push", "real")]


@pytest.mark.parametrize("cd", ["cd", "cd -"])
def test_r2_git_global_options_and_safe_cd(tmp_path, monkeypatch, cd):
    monkeypatch.setenv("HOME", str(tmp_path))
    command = ('cd "$HOME/project"; ' + cd +
               '; VAR=value git --no-pager -c a=b -C child --git-dir=x --work-tree x -P commit -m ok')
    events = extract(_write(tmp_path / "t.jsonl", _pair(command, "[v2 abc1234]")))["events"]
    assert events[0]["cwd"] == str(tmp_path / "project" / "child")
    assert events[0]["kind"] == "commit"
    command = 'cd ~/project; git --git-dir x push origin main'
    assert extract(_write(tmp_path / "t.jsonl", _pair(command)))["events"][0]["cwd"] == str(tmp_path / "project")


@pytest.mark.parametrize("method,path,kind", [
    ("-X POST", "projects/12/merge_requests", "mr_create"),
    ("--method POST", "projects/12/merge_requests", "mr_create"),
    ("-X PUT", "projects/12/merge_requests/4/merge", "mr_merge"),
])
@pytest.mark.parametrize("result", ["", '{"web_url":"https://example.test/mr/4"}'])
def test_f8_glab_api(tmp_path, method, path, kind, result):
    command = f'glab -R x api --hostname example.test {method} "{path}" -f title=hello'
    event = extract(_write(tmp_path / "t.jsonl", _pair(command, result)))["events"][0]
    assert (event["kind"], event["ref"]) == (kind, "https://example.test/mr/4" if result else path)


def test_r8_subcommand_detail_redacted(tmp_path):
    command = ('echo private; git -c remote.x.url=https://user:pass@example.test/r push origin main '
               '--token secret1 -t secret2 -H "PRIVATE-TOKEN: secret3" '
               '-H "Authorization: Bearer secret4"; echo other')
    detail = extract(_write(tmp_path / "t.jsonl", _pair(command)))["events"][0]["detail"]
    assert detail.startswith("git ")
    assert "https://***@example.test/r" in detail
    for secret in ("private", "user:pass", "secret1", "secret2", "secret3", "secret4", "other"):
        assert secret not in detail


def test_mixed_session_ids_use_transcript_filename(tmp_path):
    records = _pair("git commit -m x", "[main abc1234]")
    records[-1]["sessionId"] = "fork"
    assert extract(_write(tmp_path / "own-id.jsonl", records))["session"]["session_id"] == "own-id"


def test_r1_commands_after_heredoc_and_continued_pipe(tmp_path):
    command = "cat <<EOF\nbody\nEOF\ngit push origin real"
    events = extract(_write(tmp_path / "t.jsonl", _pair(command)))["events"]
    assert [(e["kind"], e["ref"]) for e in events] == [("push", "real")]
    assert not extract(_write(tmp_path / "t.jsonl", _pair("echo x |\ngit push origin phantom")))["events"]


def test_r1_quoted_standalone_operator(tmp_path):
    import shlex
    events = extract(_write(tmp_path / "t.jsonl", _pair('git commit -m ";"', "[v2 abc1234]")))["events"]
    assert shlex.split(events[0]["detail"]) == ["git", "commit", "-m", ";"]


def test_r8_separate_authorization_bearer(tmp_path):
    command = "git push origin main --header Authorization: Bearer secret-value"
    detail = extract(_write(tmp_path / "t.jsonl", _pair(command)))["events"][0]["detail"]
    assert "secret-value" not in detail and "Bearer" not in detail


def test_r1_comments_do_not_hide_next_command(tmp_path):
    command = 'echo x # don\'t git push phantom\ngit commit -m "fix # punctuation"\ngit push origin real'
    events = extract(_write(tmp_path / "t.jsonl", _pair(command, "[v2 abc1234]")))["events"]
    assert [(e["kind"], e["ref"]) for e in events] == [("commit", "abc1234"), ("push", "real")]


def test_r8_bearer_value_after_combined_header_name(tmp_path):
    command = 'git push origin main --header "Authorization: Bearer" secret-value'
    detail = extract(_write(tmp_path / "t.jsonl", _pair(command)))["events"][0]["detail"]
    assert "secret-value" not in detail


def test_r1_blank_lines_in_pipeline_rhs(tmp_path):
    command = "echo x |\n\ngit push origin phantom\ngit push origin real"
    events = extract(_write(tmp_path / "t.jsonl", _pair(command)))["events"]
    assert [(e["kind"], e["ref"]) for e in events] == [("push", "real")]


@pytest.mark.parametrize("redirect", ["2>&1", "2>error.log", "> out.log", ">> out.log",
                                    "< input.txt", "&>all.log", "1>&2", '2>"error log"'])
def test_redirection_removed_from_detail_and_push_ref(tmp_path, redirect):
    data = extract(_write(tmp_path / "s.jsonl", _pair("git push origin " + redirect, "", cwd=str(tmp_path))))
    event = data["events"][0]
    assert event["detail"] == "git push origin"
    assert event["ref"] == event["branch"]


def test_redirection_compound_commands_and_numeric_branch(tmp_path):
    data = extract(_write(tmp_path / "s.jsonl", _pair(
        "git push origin main2>out 2>&1 && git commit -q -m 'keep > text'", "", cwd=str(tmp_path))))
    assert [(e["kind"], e["ref"], e["detail"]) for e in data["events"]] == [
        ("push", "main2", "git push origin main2"),
        ("commit", "", "git commit -q -m 'keep > text'")]


def test_git_env_and_expanded_c_option(monkeypatch):
    import extract
    monkeypatch.setenv("HOME", "/tmp/example-home")
    monkeypatch.setenv("DIARY_PROJECT", "/tmp/example-project")
    for path, expected in [("~/p", "/tmp/example-home/p"),
                           ("$DIARY_PROJECT", "/tmp/example-project")]:
        words, cwd = next(extract._commands("env VAR=x git -C " + path + " push", "/tmp"))
        normalized, actual = extract._normalized(words, cwd)
        assert normalized == ["git", "push"]
        assert actual == expected


@pytest.mark.parametrize("words, secret", [
    (["git", "-c", "http.extraHeader=Authorization: Bearer secret-one", "push"], "secret-one"),
    (["glab", "api", "--header=PRIVATE-TOKEN: secret-two"], "secret-two"),
    (["glab", "api", "--header=Authorization: Basic secret-three"], "secret-three"),
    (["git", "push", "https://host/p?token=secret-four&x=1"], "secret-four"),
    (["glab", "--token=secret-five", "api"], "secret-five"),
])
def test_embedded_secret_redaction(words, secret):
    import extract
    detail = extract._detail(words)
    assert secret not in detail
    assert "***" in detail
