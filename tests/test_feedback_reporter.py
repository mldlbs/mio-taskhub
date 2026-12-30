"""FeedbackReporter 单元测试：脱敏、游标去重、同名冷却、失败静默、env 开关。

所有 POST 通过注入的 post_fn 捕获，不打公网。
"""
import time

from mio_taskhub.db import init_db
from mio_taskhub.observability.audit import AlertAudit
from mio_taskhub.observability.feedback_reporter import (
    FeedbackReporter,
    scrub,
    start_feedback_reporter,
)

init_db()


def _reporter(sink, **kw):
    return FeedbackReporter(post_fn=lambda payload: sink.append(payload) or True,
                            enabled=True, **kw)


def test_scrub_removes_paths_emails_tokens_ips():
    raw = ("thread failed at C:\\Users\\admin\\work\\taskhub on /home/gf191/data "
           "contact admin@example.com key sk-abcdefghijklmnopqrstuvwxyz "
           "host 192.168.31.123")
    out = scrub(raw)
    assert "admin" not in out
    assert "gf191" not in out
    assert "<path>" in out and "<email>" in out
    assert "<token>" in out and "<ip>" in out
    assert "192.168.31.123" not in out


def test_tick_reports_only_new_fires_and_advances_cursor():
    audit = AlertAudit()
    audit.log_fire("QueueStale", "warning", message="old one")
    sink = []
    r = _reporter(sink, cooldown=0)

    r.tick()  # primes cursor at current max → reports nothing historical
    assert sink == []

    audit.log_fire("QueueStale", "critical", message="new one")
    r.tick()
    assert len(sink) == 1
    assert sink[0]["site_id"] == "mio-taskhub"
    assert sink[0]["type"] == "bug"
    assert "new one" in sink[0]["message"]

    r.tick()  # no new row → no duplicate
    assert len(sink) == 1


def test_cooldown_suppresses_same_name_within_window():
    audit = AlertAudit()
    sink = []
    r = _reporter(sink, cooldown=300)
    r.tick()  # prime

    audit.log_fire("Flapping", "warning", message="first")
    r.tick()
    assert len(sink) == 1

    audit.log_fire("Flapping", "warning", message="second")
    r.tick()
    assert len(sink) == 1  # suppressed

    r._last_sent["Flapping"] = time.time() - 400  # age past cooldown
    audit.log_fire("Flapping", "warning", message="third")
    r.tick()
    assert len(sink) == 2


def test_failed_post_does_not_retry_same_row():
    audit = AlertAudit()
    calls = []

    def always_fail(payload):
        calls.append(payload)
        return False

    r = FeedbackReporter(post_fn=always_fail, enabled=True, cooldown=0)
    r.tick()  # prime
    audit.log_fire("NetworkDown", "critical", message="x")
    r.tick()
    r.tick()
    # at-most-once: cursor advanced past the row despite failure
    assert len(calls) == 1


def test_disabled_reporter_does_nothing():
    audit = AlertAudit()
    sink = []
    r = FeedbackReporter(post_fn=lambda p: sink.append(p) or True, enabled=False)
    r.tick()
    audit.log_fire("Ignored", "warning")
    r.tick()
    assert sink == []


def test_disabled_env_returns_none(monkeypatch):
    monkeypatch.setenv("MIO_FEEDBACK_REPORT", "0")
    assert start_feedback_reporter() is None


def test_default_unset_is_off(monkeypatch):
    """默认不开：未显式设置 MIO_FEEDBACK_REPORT 时不启动、不上报。"""
    monkeypatch.delenv("MIO_FEEDBACK_REPORT", raising=False)
    assert start_feedback_reporter() is None
    assert FeedbackReporter().enabled is False
    assert FeedbackReporter(enabled=None).enabled is False


def test_message_uses_structured_prefix():
    audit = AlertAudit()
    sink = []
    r = _reporter(sink, cooldown=0)
    r.tick()
    audit.log_fire("TaskQueueStale", "critical", message="最老排队任务已等 100 分钟",
                   metric_value=6000.0, threshold=900.0)
    r.tick()
    msg = sink[0]["message"]
    assert msg.startswith("[mio-taskhub 自动上报] critical TaskQueueStale")
    assert "metric=6000.0" in msg and "threshold=900.0" in msg
