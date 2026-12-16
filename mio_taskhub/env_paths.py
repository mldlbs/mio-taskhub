# -*- coding: utf-8 -*-
"""Fail-closed path resolution for environment overrides."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Union


class EnvPathError(ValueError):
    """Invalid path supplied through an environment variable."""


def env_path(name: str, default: Union[str, Path],
             *, allow_relative: bool = False) -> Path:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return Path(default)
    value = raw.strip()
    if "\x00" in value:
        raise EnvPathError(f"{name} contains NUL byte")
    path = Path(value).expanduser()
    if not path.is_absolute() and not allow_relative:
        raise EnvPathError(
            f"{name} must be an absolute path (got {raw!r}); refusing to "
            "silently fall back to the default directory")
    try:
        path.resolve()
    except OSError as exc:
        raise EnvPathError(f"{name} cannot be resolved: {exc}") from exc
    return path
