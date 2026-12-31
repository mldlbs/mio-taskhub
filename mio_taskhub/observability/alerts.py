"""Built-in lightweight alerting for mio-taskhub.

Evaluates alert rules against live metrics and exposes them via /api/v1/alerts.
No external Prometheus/Alertmanager required — suitable for single-EXE deployment.
"""
import logging
import time
from dataclasses import dataclass, field
from threading import Lock

from sqlmodel import Session, text

from mio_taskhub import mio_runtime as mio_rt
from mio_taskhub.background import get_thread_health
from mio_taskhub.db import engine
from mio_taskhub.middleware import get_http_metrics
from mio_taskhub.observability.audit import AlertAudit

logger = logging.getLogger("mio_taskhub.observability.alerts")

_audit = AlertAudit()

_status_lock = Lock()


@dataclass
class Alert:
    name: str
    severity: str
    message: str
    fired_at: float = 0.0
    resolved_at: float = 0.0
    value: float = 0.0
    labels: dict = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.fired_at > 0 and self.resolved_at == 0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "severity": self.severity,
            "message": self.message,
            "active": self.active,
            "fired_at": self.fired_at or None,
            "resolved_at": self.resolved_at or None,
            "value": self.value,
            "labels": self.labels,
        }


class AlertManager:
    """Evaluates alert rules against live metrics and exposes status."""

    def __init__(self):
        self._alerts: dict[str, Alert] = {}
        self._last_eval = 0.0
        self._eval_interval = 30
        self._condition_since: dict[str, float] = {}

    def _check_threads(self) -> list[Alert]:
        results: list[Alert] = []
        ts = get_thread_health()
        now = time.time()

        for thread_name, data in ts.items():
            alive = data.get("alive", False)
            age = data.get("age_seconds", 0)
            if age == float("inf"):
                age = now
            failures = data.get("consecutive_failures", 0)

            if not alive:
                results.append(Alert(
                    name=f"ThreadDead_{thread_name}",
                    severity="critical",
                    message=f"Thread {thread_name} is dead (no heartbeat)",
                    fired_at=now,
                    value=age,
                    labels={"thread": thread_name},
                ))
            elif age > 120:
                results.append(Alert(
                    name=f"ThreadStalled_{thread_name}",
                    severity="critical",
                    message=f"Thread {thread_name} heartbeat age {age:.0f}s > 120s",
                    fired_at=now - max(age - 120, 0),
                    value=age,
                    labels={"thread": thread_name},
                ))
            elif failures > 3:
                results.append(Alert(
                    name=f"ThreadFailures_{thread_name}",
                    severity="critical",
                    message=f"Thread {thread_name} has {failures} consecutive failures",
                    fired_at=now,
                    value=failures,
                    labels={"thread": thread_name},
                ))

        return results

    def _check_tasks(self) -> list[Alert]:
        """活性指标：队列陈旧、状态机停摆、无消费者、调度状态丢失。"""
        results: list[Alert] = []
        now = time.time()
        try:
            with Session(engine) as s:
                queued = s.exec(text(
                    "SELECT COUNT(*), "
                    "MIN(julianday('now')-julianday(COALESCE(last_transition_at, created_at)))*86400.0 "
                    "FROM task WHERE state='QUEUED'"
                )).first()
                q_count = int((queued or (0, 0))[0] or 0)
                q_age = float((queued or (0, 0))[1] or 0)

                transitions = s.exec(text(
                    "SELECT COUNT(*) FROM taskevent "
                    "WHERE created_at >= datetime('now', '-2 hours')"
                )).first()
                t_count = int((transitions or (0,))[0] or 0)

                online = s.exec(text(
                    "SELECT COUNT(*) FROM agent WHERE status='online'"
                )).first()
                o_count = int((online or (0,))[0] or 0)

                scheduler = s.exec(text(
                    "SELECT COUNT(*) FROM scheduledjob "
                    "WHERE enabled=1 AND next_run_at IS NULL"
                )).first()
                s_count = int((scheduler or (0,))[0] or 0)
        except Exception:
            return results

        if q_count and q_age >= 900:
            severity = "critical" if q_age >= 3600 else "warning"
            incident = q_age >= 86400
            results.append(Alert(
                name="TaskQueueStale",
                severity=severity,
                message=("事故级：" if incident else "")
                        + f"最老排队任务已等 {q_age/60:.0f} 分钟（{q_count} 条 QUEUED）",
                fired_at=now - max(q_age - 900, 0),
                value=q_age,
                labels={"queued": q_count, "incident": incident},
            ))
        if q_count and t_count == 0:
            results.append(Alert(
                name="NoTaskTransition",
                severity="critical",
                message="状态机 2 小时无跃迁，队列无人消费",
                fired_at=now,
                value=0,
                labels={"queued": q_count},
            ))
        if q_count and o_count == 0:
            since = self._condition_since.setdefault("NoConsumers", now)
            if now - since >= 300:
                results.append(Alert(
                    name="NoConsumers",
                    severity="critical",
                    message=f"0 个消费者在线，{q_count} 条任务无人认领（持续 {int(now-since)//60} 分钟）",
                    fired_at=since,
                    value=0,
                    labels={"queued": q_count},
                ))
        else:
            self._condition_since.pop("NoConsumers", None)
        if s_count:
            results.append(Alert(
                name="SchedulerStateLost",
                severity="critical",
                message=f"{s_count} 条已启用定时任务 next_run 为空",
                fired_at=now,
                value=s_count,
            ))
        return results

    def _check_http(self) -> list[Alert]:
        results: list[Alert] = []
        hm = get_http_metrics()
        now = time.time()

        total = hm.get("request_count_total", 0)
        # P1-OBS/F10：只计**服务端错误（5xx）**——4xx 是客户端错误（404/422/409 等正常操作），
        # 不应触发告警。此前 `sum(error_count.values())` 把 4xx 计入 → 实测 79.5% 误报
        # （11139 全 4xx、0 个 5xx），HighHttpErrorRate 长期空转告警。
        errors = hm.get("error_count", {}).get("5xx", 0)
        if total > 10 and errors / total > 0.05:
            results.append(Alert(
                name="HighHttpErrorRate",
                severity="warning",
                message=f"HTTP 服务端错误率 {errors/total*100:.1f}%（{errors}/{total} 请求，仅 5xx）超过 5% 阈值",
                fired_at=now,
                value=errors / total,
            ))

        active = hm.get("active_requests", 0)
        if active > 100:
            results.append(Alert(
                name="HighActiveRequests",
                severity="warning",
                message=f"{active} active HTTP requests > 100",
                fired_at=now,
                value=active,
            ))

        return results

    def _check_contract(self) -> list[Alert]:
        """mio CLI 契约冒烟（只读缓存，不在评估环里跑 CLI）。

        - 未跑过 / runtime 缺失（设计上的正常态）/ 结果过期（>3×间隔，Job 可能死了）
          → 不告警（fail-open，与 mio_runtime 设计一致）；
        - 缓存显示探针失败 → fire；恢复 → evaluate 的差分逻辑自动 resolve。
        """
        last = mio_rt.contract_last()
        if not last or not last.get("available") or not last.get("epoch"):
            return []
        now = time.time()
        stale_after = max(float(last.get("interval_s") or 3600) * 3, 6 * 3600)
        if now - float(last["epoch"]) > stale_after:
            return []
        if last.get("ok"):
            return []
        failed = [p for p in last.get("probes", []) if not p.get("ok")]
        parts = [p["name"] + (f"(缺 {','.join(p['missing'])})" if p.get("missing") else "")
                 for p in failed]
        return [Alert(
            name="MioContractDrift",
            severity="warning",
            message=f"mio CLI 契约冒烟失败：{'; '.join(parts) or last.get('reason') or 'unknown'}",
            fired_at=float(last["epoch"]),
            value=float(len(failed)),
            labels={"source": "mio-contract"},
        )]

    def evaluate(self) -> list[Alert]:  # noqa: C901
        now = time.time()
        if now - self._last_eval < self._eval_interval:
            return [a for a in self._alerts.values() if a.active]

        with _status_lock:
            previously_active = {n for n, a in self._alerts.items() if a.active}

            new_alerts: dict[str, Alert] = {}
            for alert in self._check_threads():
                new_alerts[alert.name] = alert
            for alert in self._check_tasks():
                new_alerts[alert.name] = alert
            for alert in self._check_http():
                new_alerts[alert.name] = alert
            for alert in self._check_contract():
                new_alerts[alert.name] = alert

            currently_active = {n for n in new_alerts if new_alerts[n].active}

            # Collect audit events (no DB writes under lock)
            audit_events: list[tuple[str, str, str, str, float | None, None]] = []
            for name in currently_active - previously_active:
                a = new_alerts[name]
                audit_events.append(("fire", name, a.severity, a.message, a.value, None))

            for name, old in self._alerts.items():
                if old.active and name not in new_alerts:
                    old.resolved_at = now
                    new_alerts[name] = old
                    duration = now - old.fired_at if old.fired_at else None
                    audit_events.append(("resolve", name, old.severity, f"resolved: {old.message}", duration, None))

            self._alerts = new_alerts
            self._last_eval = now

        # Flush audit events outside the lock
        for ev in audit_events:
            try:
                if ev[0] == "fire":
                    _audit.log_fire(ev[1], ev[2], message=ev[3], metric_value=ev[4])
                else:
                    _audit.log_resolve(ev[1], message=ev[3], duration_seconds=ev[4], severity=ev[2])
            except Exception:
                logger.exception("Failed to write audit event")

        active = [a for a in self._alerts.values() if a.active]
        if active:
            logger.warning("Active alerts: %s", [a.name for a in active])
        return active

    def get_all(self) -> list[dict]:
        with _status_lock:
            return [a.to_dict() for a in self._alerts.values()]

    def get_active(self) -> list[dict]:
        self.evaluate()
        with _status_lock:
            return [a.to_dict() for a in self._alerts.values() if a.active]


class _AlertManagerState:
    manager: AlertManager | None = None


_alert_manager_state = _AlertManagerState()


def get_alert_manager() -> AlertManager | None:
    return _alert_manager_state.manager


def init_alert_manager() -> AlertManager:
    _alert_manager_state.manager = AlertManager()
    logger.info("AlertManager initialized (eval interval: %ds)", _alert_manager_state.manager._eval_interval)
    return _alert_manager_state.manager
