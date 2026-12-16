# -*- coding: utf-8 -*-
"""Redacted diagnostic bundle for mio-taskhub.

Never include tokens, secrets, cookies, task descriptions, or full log lines
without redaction. The output is meant to be attached to issues.
"""
from __future__ import annotations

import os
import platform
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

SENSITIVE_KEY = re.compile(
    r"(?i)(token|secret|password|passwd|authorization|cookie|api[_-]?key|"
    r"credential|private[_-]?key|signing)")
SENSITIVE_VALUE = re.compile(
    r"(?i)(bearer\s+\S+|sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|"
    r"github_pat_[A-Za-z0-9_]{10,}|[A-Za-z0-9_-]{32,})")
SAFE_ENV_KEYS = (
    "MIO_TASKHUB_PORT", "MIO_TASKHUB_RATE_LIMIT",
    "MIO_TASKHUB_TIMEOUT_SECONDS", "MIO_MATERIALS_AUTOSTART",
    "MIO_UPDATE_BASE_URL", "MIO_MCP_ALLOW_DESTRUCTIVE",
)


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if SENSITIVE_KEY.search(str(k)):
                out[k] = "***"
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        text = SENSITIVE_VALUE.sub("***", value)
        for env_key in ("MIO_TASKHUB_TOKEN", "MIO_APPROVAL_SECRET",
                        "MIO_UPDATE_SIGNING_KEY_FILE"):
            secret = os.environ.get(env_key)
            if secret and len(secret) >= 8:
                text = text.replace(secret, "***")
        return text
    return value


def _db_stats(db_path: Path) -> Dict[str, Any]:
    if not db_path.exists():
        return {"exists": False}
    stats: Dict[str, Any] = {"exists": True}
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        tables = {r[0] for r in conn.execute(
            "select name from sqlite_master where type='table'")}
        if "task" in tables:
            stats["tasks_by_state"] = dict(conn.execute(
                "select state, count(*) from task group by 1").fetchall())
        if "agent" in tables:
            stats["agents_by_status"] = dict(conn.execute(
                "select status, count(*) from agent group by 1").fetchall())
        if "run" in tables:
            stats["runs_by_state"] = dict(conn.execute(
                "select state, count(*) from run group by 1").fetchall())
        if "material" in tables:
            stats["materials_by_status"] = dict(conn.execute(
                "select status, count(*) from material group by 1").fetchall())
        if "material_source" in tables:
            stats["material_sources"] = conn.execute(
                "select count(*) from material_source").fetchone()[0]
        cols = [r[1] for r in conn.execute("pragma table_info(task)")]
        stats["task_has_updated_at"] = "updated_at" in cols
        stats["integrity"] = conn.execute("pragma integrity_check").fetchone()[0]
        conn.close()
    except Exception as exc:
        stats["error"] = redact(str(exc))[:300]
    return stats


def _tail_log(log_path: Path, lines: int) -> list:
    if not log_path.exists():
        return []
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return [redact(line) for line in content[-lines:]]
    except Exception as exc:
        return [f"log_read_error: {redact(str(exc))[:200]}"]


def collect(db_path: Optional[Path] = None,
            log_path: Optional[Path] = None,
            lines: int = 50) -> Dict[str, Any]:
    from mio_taskhub.version import __version__
    home = Path(os.path.expanduser("~/.mio_taskhub"))
    db = db_path or Path(os.environ.get("MIO_TASKHUB_DB", home / "taskhub.db"))
    log = log_path or home / "runtime.log"
    env = {k: os.environ.get(k) for k in SAFE_ENV_KEYS if os.environ.get(k) is not None}
    return {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "app": {
            "version": __version__,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "frozen": bool(getattr(__import__("sys"), "frozen", False)),
        },
        "db": _db_stats(Path(db)),
        "env": redact(env),
        "log_tail": _tail_log(Path(log), lines),
        "redacted": True,
    }
