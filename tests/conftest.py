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
