"""Shared location for capture checkpoints and related private state."""
import os
from pathlib import Path


def state_dir() -> Path:
    return Path(os.environ.get(
        "SESSION_DIARY_STATE_DIR",
        Path.home() / ".local" / "state" / "claude-session-diary",
    )).expanduser()
