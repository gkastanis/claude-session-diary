"""Private and repeatable transcript archives."""
import gzip
import os
import stat

from archive import archive


def test_archive_private_idempotent_and_refreshes(tmp_path):
    source = tmp_path / "project" / "session.jsonl"
    source.parent.mkdir()
    source.write_text('{"sessionId":"session"}\n')
    target = archive(source, "session")
    assert target.name == "session.jsonl.gz"
    assert target.parent.name == "project"
    assert gzip.decompress(target.read_bytes()) == source.read_bytes()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.parent.parent.stat().st_mode) == 0o700
    before = target.stat().st_mtime_ns
    assert archive(source, "session") == target
    assert target.stat().st_mtime_ns == before
    source.write_text("new transcript\n")
    os.utime(target, (1, 1))
    assert archive(source, "session") == target
    assert gzip.decompress(target.read_bytes()) == b"new transcript\n"
    assert list(target.parent.iterdir()) == [target]


def test_archive_failure_and_unsafe_id(tmp_path, monkeypatch):
    assert archive(tmp_path / "missing", "session") is None
    assert archive(tmp_path / "missing", "../escape") is None
    source = tmp_path / "session.jsonl"
    source.write_text("example\n")
    monkeypatch.setattr(os, "replace", lambda *a: 1 / 0)
    assert archive(source, "session") is None
    errors = []
    assert archive(source, "session", errors) is None
    assert errors == ["ZeroDivisionError: division by zero"]
    errors = []
    assert archive(source, "../escape", errors) is None
    assert errors == ["unsafe session id"]
    assert not list((tmp_path / "archive" / tmp_path.name).glob("*"))


def test_nested_archive_directories_are_private(tmp_path, monkeypatch):
    root = tmp_path / "nested" / "deeper" / "archive"
    monkeypatch.setenv("SESSION_DIARY_ARCHIVE_DIR", str(root))
    source = tmp_path / "t.jsonl"
    source.write_text("fixture\n")
    assert archive(source, "sid") is not None
    for path in (root, root.parent, root.parent.parent):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_r9_existing_directories_are_not_chmodded(tmp_path, monkeypatch):
    from pathlib import Path
    import archive
    source = tmp_path / "project" / "s.jsonl"
    source.parent.mkdir()
    source.write_text("{}\n")
    root = tmp_path / "existing"
    directory = root / "project"
    directory.mkdir(parents=True)
    monkeypatch.setenv("SESSION_DIARY_ARCHIVE_DIR", str(root))
    original = Path.chmod
    def forbid_existing(path, mode, *args, **kwargs):
        if path in (root, directory):
            raise PermissionError("existing mount directory")
        return original(path, mode, *args, **kwargs)
    monkeypatch.setattr(Path, "chmod", forbid_existing)
    target = archive.archive(source, "s")
    assert target is not None and target.is_file()
