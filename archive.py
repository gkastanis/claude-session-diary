"""Private, atomic gzip copies of session transcripts."""
from __future__ import annotations

import gzip
import os
import shutil
import tempfile
from pathlib import Path


def archive_dir() -> Path:
    return Path(os.environ.get("SESSION_DIARY_ARCHIVE_DIR",
                               Path.home() / ".local/share/claude-session-diary/archive"))


def archive(transcript_path, session_id, errors=None) -> Path | None:
    """Copy the transcript to the archive as gzip. On failure return None and,
    when an errors list is given, append the reason to it."""
    temporary = None
    try:
        source = Path(transcript_path).absolute()
        # Session ids name files, never directories.
        if not isinstance(session_id, str) or not session_id or Path(session_id).name != session_id:
            if errors is not None:
                errors.append("unsafe session id")
            return None
        root = archive_dir()
        directory = root / source.parent.name
        missing = []
        parent = directory
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for parent in reversed(missing):
            try:
                parent.mkdir(mode=0o700)
            except FileExistsError:
                continue
            parent.chmod(0o700)
        target = directory / f"{session_id}.jsonl.gz"
        if target.exists() and target.stat().st_mtime_ns >= source.stat().st_mtime_ns:
            target.chmod(0o600)
            return target
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as fh:
            temporary = Path(fh.name)
            os.fchmod(fh.fileno(), 0o600)
            with source.open("rb") as src, gzip.GzipFile(fileobj=fh, mode="wb") as dest:
                shutil.copyfileobj(src, dest)
        os.replace(temporary, target)
        return target
    except Exception as exc:
        if errors is not None:
            errors.append(f"{type(exc).__name__}: {exc}"[:200])
        return None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
