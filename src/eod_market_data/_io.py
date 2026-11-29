"""Atomic file writes and SHA-256 digests with no external dependencies."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path


def digest(path: str | Path) -> str:
    """Return the hex SHA-256 digest of a file."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def atomic_write(path: str | Path, data: str | bytes) -> None:
    """Write bytes or UTF-8 text atomically via same-directory temp file + fsync + replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(data.encode("utf-8") if isinstance(data, str) else data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
