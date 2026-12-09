"""Shared pytest fixtures for claude-session-diary tests."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


import pytest


@pytest.fixture(autouse=True)
def _isolated_state_dir(monkeypatch, tmp_path):
    """Keep capture.py's per-session state out of the real ~/.local/state."""
    import capture
    monkeypatch.setattr(capture, "STATE_DIR", tmp_path / "state")
    monkeypatch.setenv("SESSION_DIARY_LEDGER", "1")
    monkeypatch.setenv("SESSION_DIARY_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SESSION_DIARY_ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("SESSION_DIARY_LEDGER_DB", str(tmp_path / "state" / "ledger.db"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path) + ":" + str(tmp_path.parent))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Diary Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "diary@example.test")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Diary Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "diary@example.test")


@pytest.fixture(autouse=True)
def _radar_temp_root(monkeypatch, tmp_path):
    # Real production radar excludes OS temp repos. Most fixtures intentionally
    # exercise its other checks against real git repositories in pytest temp.
    import radar
    (tmp_path / "os-temp").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "os-temp"))
    monkeypatch.setattr(radar, "_temp_root", lambda: tmp_path / "os-temp")
