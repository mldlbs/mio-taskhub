"""Atomic small-file writes (temp file + fsync + replace)."""
from __future__ import annotations

import contextlib
import json
import os
import uuid
from pathlib import Path
from typing import Any


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    raw_fd = os.open(tmp, flags, mode)
    fd: int | None = raw_fd
    try:
        with os.fdopen(raw_fd, "wb") as fh:
            fd = None
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def atomic_write_text(path: Path | str, text: str, *, encoding: str = "utf-8",
                      mode: int = 0o600) -> None:
    atomic_write_bytes(Path(path), text.encode(encoding), mode=mode)


def atomic_write_json(path: Path, payload: Any, *, indent: int = 2,
                      ensure_ascii: bool = False) -> None:
    text = json.dumps(payload, ensure_ascii=ensure_ascii, indent=indent)
    atomic_write_text(path, text)
