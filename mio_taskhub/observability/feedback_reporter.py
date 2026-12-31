"""Automatic feedback reporter: forwards fired alerts to the public feedback endpoint.

Design constraints (mirrors alert_rules / background worker conventions):
- Reads persisted ``alertaudit`` fire events instead of hooking the in-memory
  AlertManager, because evaluate() only runs when something polls it and short
  alerts would otherwise be missed. The audit table is the durable queue.
- at-most-once delivery: the id cursor advances on every processed row, whether
  the POST succeeded or not. A failing endpoint must not cause a retry storm.
- Same-name cooldown suppresses flapping alerts (fire/resolve/fire in a row).
- All network errors are swallowed and logged; reporting never affects the hub.
- Disabled by default (``MIO_FEEDBACK_REPORT`` unset). Reporting leaves the
  machine, so it requires explicit consent: set ``MIO_FEEDBACK_REPORT=1``.
"""
import json
import logging
import os
import re
import time
import urllib.request
from contextlib import suppress

from sqlalchemy import text

from mio_taskhub.background import BackgroundWorker
from mio_taskhub.db import engine

logger = logging.getLogger("mio_taskhub.observability.feedback_reporter")

DEFAULT_URL = "https://crlkcloud.cyou/feedback/api/feedback"
DEFAULT_SITE_ID = "mio-taskhub"
DEFAULT_INTERVAL_S = 60.0
DEFAULT_COOLDOWN_S = 300.0
BATCH_SIZE = 20

# Desensitization: feedback leaves the machine, so strip anything identifying.
_WIN_PATH = re.compile(r"[A-Za-z]:\\(?:[^\s\"']+)")
_UNIX_PATH = re.compile(r"/(?:home|Users|root|tmp|var/log)(?:[^\s\"']*)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_TOKEN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|[A-Fa-f0-9]{32,})\b")
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def scrub(text_value: str) -> str:
    """Remove filesystem paths, emails, tokens and IPs from an alert message."""
    if not text_value:
        return ""
    out = _TOKEN.sub("<token>", str(text_value))
    out = _EMAIL.sub("<email>", out)
    out = _WIN_PATH.sub("<path>", out)
    out = _UNIX_PATH.sub("<path>", out)
    return _IP.sub("<ip>", out)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


class FeedbackReporter(BackgroundWorker):
    """Polls alertaudit for new fires and POSTs them as feedback entries."""

    def __init__(self, poll_interval=None, cooldown=None, url=None,
                 site_id=None, post_fn=None, enabled=None, batch=BATCH_SIZE):
        interval = float(poll_interval) if poll_interval is not None \
            else _env_float("MIO_FEEDBACK_INTERVAL", DEFAULT_INTERVAL_S)
        super().__init__("feedback-reporter", max(interval, 5.0))
        self.enabled = _env_bool("MIO_FEEDBACK_REPORT", False) if enabled is None else enabled
        self.cooldown = float(cooldown) if cooldown is not None \
            else _env_float("MIO_FEEDBACK_COOLDOWN", DEFAULT_COOLDOWN_S)
        self.url = url or os.environ.get("MIO_FEEDBACK_URL") or DEFAULT_URL
        self.site_id = site_id or os.environ.get("MIO_FEEDBACK_SITE_ID") or DEFAULT_SITE_ID
        self.batch = max(int(batch), 1)
        self._post = post_fn or self._post_http
        self._cursor: int | None = None      # last processed alertaudit id
        self._last_sent: dict[str, float] = {}  # alert_name -> epoch of last POST

    def _prime_cursor(self):
        """Skip historical alerts: start from the current max id."""
        with engine.connect() as conn:
            row = conn.execute(text("SELECT COALESCE(MAX(id), 0) FROM alertaudit")).first()
        self._cursor = int((row or (0,))[0] or 0)

    def _fetch_new(self) -> list[dict]:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT id, ts, alert_name, severity, message, metric_value, threshold "
                "FROM alertaudit WHERE action='fire' AND id > :cursor ORDER BY id LIMIT :lim"
            ), {"cursor": self._cursor, "lim": self.batch}).mappings().all()
        return [dict(r) for r in rows]

    def _build_message(self, row: dict) -> str:
        parts = [
            f"[mio-taskhub 自动上报] {row.get('severity', '')} {row.get('alert_name', '')}",
            scrub(row.get("message") or ""),
        ]
        meta = []
        if row.get("metric_value") is not None:
            meta.append(f"metric={row['metric_value']}")
        if row.get("threshold") is not None:
            meta.append(f"threshold={row['threshold']}")
        if row.get("ts"):
            with suppress(TypeError, ValueError, OSError):
                meta.append("time=" + time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(float(row["ts"]))))
        if meta:
            parts.append(" ".join(meta))
        return "\n".join(p for p in parts if p)

    def _post_http(self, payload: dict) -> bool:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310
            self.url, data=data,
            # Cloudflare 错误 1010：默认 Python-urllib UA 被拒（2026-12-15 实测 403），
            # 必须带浏览器 UA 才能过边缘节点。
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310
                if resp.status != 200:
                    logger.warning("feedback report HTTP %s", resp.status)
                    return False
            return True
        except Exception as e:  # network down must never affect the hub
            logger.warning("feedback report failed: %s", e)
            return False

    def tick(self):
        if not self.enabled:
            return
        if self._cursor is None:
            self._prime_cursor()
        rows = self._fetch_new()
        for row in rows:
            # at-most-once: advance past every row we've seen, sent or not
            self._cursor = max(self._cursor, row["id"])
            name = row.get("alert_name") or ""
            now = time.time()
            if now - self._last_sent.get(name, 0) < self.cooldown:
                continue
            ok = self._post({
                "site_id": self.site_id,
                "type": "bug",
                "message": self._build_message(row),
            })
            if ok:
                self._last_sent[name] = now
                logger.info("feedback reported: %s (id=%s)", name, row["id"])

    def report_now(self, alert_name: str, message: str, severity: str = "warning") -> bool:
        """Manual one-shot report (used by end-to-end verification)."""
        return self._post({
            "site_id": self.site_id,
            "type": "bug",
            "message": f"[mio-taskhub 自动上报] {severity} {alert_name}\n{scrub(message)}",
        })


class _ReporterState:
    reporter: FeedbackReporter | None = None


_reporter_state = _ReporterState()


def start_feedback_reporter() -> FeedbackReporter | None:
    """Start the singleton reporter. Returns None when disabled or already running."""
    if not _env_bool("MIO_FEEDBACK_REPORT", False):
        logger.info("feedback reporter off; set MIO_FEEDBACK_REPORT=1 to enable")
        return None
    reporter = _reporter_state.reporter
    if reporter is not None and reporter._thread and reporter._thread.is_alive():
        return reporter
    reporter = FeedbackReporter()
    reporter.start()
    _reporter_state.reporter = reporter
    return reporter


def get_feedback_reporter() -> FeedbackReporter | None:
    return _reporter_state.reporter
