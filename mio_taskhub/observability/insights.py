import logging
import time

from sqlalchemy import text

from mio_taskhub.db import engine

logger = logging.getLogger(__name__)

THRESHOLDS: dict[str, dict[str, float]] = {
    "task_failure_rate": {"warn": 0.05, "critical": 0.15},
    "taskhub_task_failure_rate": {"warn": 0.05, "critical": 0.15},
    "task_success_rate": {"warn_low": 0.90, "critical_low": 0.80},
    "taskhub_task_success_rate": {"warn_low": 0.90, "critical_low": 0.80},
    "cpu_percent": {"warn": 80, "critical": 95},
    "memory_percent": {"warn": 80, "critical": 95},
    "db_pool_utilization": {"warn": 0.80, "critical": 0.95},
    "slo_availability_30d": {"warn_low": 0.995, "critical_low": 0.99},
    "task_avg_completion_seconds": {"warn": 300, "critical": 600},
}

RECOMMENDATIONS = {
    "task_failure_rate": "Investigate failing tasks. Check agent health and task definitions.",
    "cpu_percent": "High CPU usage. Consider reducing concurrent workers or scaling horizontally.",
    "memory_percent": "High memory usage. Check for memory leaks or increase available memory.",
    "db_pool_utilization": "DB pool near capacity. Consider increasing pool size or optimizing queries.",
    "slo_availability_30d": "SLO availability dropping. Review recent failures and error budget.",
    "task_avg_completion_seconds": "Tasks taking too long. Review task complexity and worker capacity.",
}

class InsightsEngine:
    def evaluate(self, metrics: dict) -> list:
        insights = []
        for metric_name, value in metrics.items():
            if value is None or not isinstance(value, (int, float)):
                continue
            thresholds = THRESHOLDS.get(metric_name, {})
            if not thresholds:
                continue

            if "critical" in thresholds and value >= thresholds["critical"]:
                insight = self.store(
                    "anomaly", f"Critical: {metric_name}",
                    f"{metric_name} = {value:.4f} exceeds critical threshold {thresholds['critical']}",
                    severity="critical", metric_name=metric_name, metric_value=value,
                    baseline=thresholds["critical"], recommendation=RECOMMENDATIONS.get(metric_name, "")
                )
                insights.append(insight)
            elif "critical_low" in thresholds and value <= thresholds["critical_low"]:
                insight = self.store(
                    "anomaly", f"Critical: {metric_name} low",
                    f"{metric_name} = {value:.4f} below critical threshold {thresholds['critical_low']}",
                    severity="critical", metric_name=metric_name, metric_value=value,
                    baseline=thresholds["critical_low"], recommendation=RECOMMENDATIONS.get(metric_name, ""),
                    low=True,
                )
                insights.append(insight)
            elif "warn" in thresholds and value >= thresholds["warn"]:
                insight = self.store(
                    "anomaly", f"Warning: {metric_name}",
                    f"{metric_name} = {value:.4f} exceeds warning threshold {thresholds['warn']}",
                    severity="warning", metric_name=metric_name, metric_value=value,
                    baseline=thresholds["warn"], recommendation=RECOMMENDATIONS.get(metric_name, "")
                )
                insights.append(insight)
            elif "warn_low" in thresholds and value <= thresholds["warn_low"]:
                insight = self.store(
                    "anomaly", f"Warning: {metric_name} low",
                    f"{metric_name} = {value:.4f} below warning threshold {thresholds['warn_low']}",
                    severity="warning", metric_name=metric_name, metric_value=value,
                    baseline=thresholds["warn_low"], recommendation=RECOMMENDATIONS.get(metric_name, ""),
                    low=True,
                )
                insights.append(insight)
        return insights

    def store(self, kind: str, title: str, description: str, severity: str = "info",
              metric_name: str | None = None, metric_value: float | None = None, baseline: float | None = None,
              recommendation: str | None = None, auto_action: str | None = None, low: bool = False) -> dict:
        try:
            with engine.connect() as conn:
                # Dedup: skip re-inserting an already-unacknowledged insight with the
                # same title+severity. Without this, every 60s eval re-inserts the same
                # breach and the insight list floods with duplicates.
                existing = conn.execute(
                    text("SELECT id, ts FROM insight WHERE title = :title AND severity = :severity AND acknowledged = 0 ORDER BY ts DESC LIMIT 1"),
                    {"title": title, "severity": severity}
                ).fetchone()
                if existing:
                    # 刷新当前值：命中未确认同 title 洞察时若不更新 metric_value/
                    # description，该洞察会永远停在首次告警的数值上（task b1667eae
                    # 复核发现 insight 78 长期显示 0.2533，实际已漂移到 0.372）。
                    # 同时做恢复检测：若本次调用给出的值已回到阈值以内，说明告警
                    # 自愈，把该行标 acknowledged，避免化石快照永久驻留、反复触发
                    # 派单（task e83cc9e2 变更 4）。
                    recovered = self._is_recovered(metric_value, baseline, low)
                    try:
                        conn.execute(
                            text("UPDATE insight SET ts = :ts, metric_value = :mv, "
                                 "description = :desc, baseline = :baseline, recommendation = :rec, "
                                 "acknowledged = :ack "
                                 "WHERE id = :id"),
                            {"ts": time.time(), "mv": metric_value, "desc": description,
                             "baseline": baseline, "rec": recommendation,
                             "ack": 1 if recovered else 0, "id": existing[0]}
                        )
                        conn.commit()
                    except Exception:
                        logger.exception("Failed to refresh insight %s", existing[0])
                    return {"id": existing[0], "ts": time.time(), "kind": kind, "title": title, "severity": severity,
                            "metric_value": metric_value, "recovered": recovered}
                result = conn.execute(
                    text("INSERT INTO insight (ts, kind, title, description, severity, metric_name, "
                         "metric_value, baseline, recommendation, auto_action) "
                         "VALUES (:ts, :kind, :title, :description, :severity, :metric_name, "
                         ":metric_value, :baseline, :recommendation, :auto_action)"),
                    {"ts": time.time(), "kind": kind, "title": title, "description": description,
                     "severity": severity, "metric_name": metric_name, "metric_value": metric_value,
                     "baseline": baseline, "recommendation": recommendation, "auto_action": auto_action}
                )
                conn.commit()
                return {"id": result.lastrowid, "ts": time.time(), "kind": kind, "title": title,
                        "severity": severity, "recovered": False}
        except Exception:
            logger.exception("Failed to store insight")
            return {}

    def _is_recovered(self, metric_value, baseline, low: bool = False) -> bool:
        """判断本次值是否已回到阈值以内（告警自愈）。

        - 高阈值型（value >= baseline 触发）：实时值 < baseline 即恢复。
        - 低阈值型（value <= baseline 触发，low=True）：实时值 >= baseline 才恢复。

        P1-OBS 修复：此前不区分方向，一律用 `value < baseline`，导致**低阈值**洞察
        （如 success_rate low，baseline=0.90、value=0.86）被误判为已恢复 → 立即 ack →
        下轮扫描又新建，抖动成灾（实测 7585 条 ack=1 的 success_rate-low 洞察）。
        """
        if metric_value is None or baseline is None:
            return False
        try:
            v = float(metric_value)
            b = float(baseline)
            return v >= b if low else v < b
        except (TypeError, ValueError):
            return False

    def recent(self, limit: int = 20, kind: str | None = None) -> list:
        try:
            with engine.connect() as conn:
                if kind:
                    result = conn.execute(text("SELECT * FROM insight WHERE kind = :kind ORDER BY ts DESC LIMIT :limit"), {"kind": kind, "limit": limit})
                else:
                    result = conn.execute(text("SELECT * FROM insight ORDER BY ts DESC LIMIT :limit"), {"limit": limit})
                return [dict(row._mapping) for row in result]
        except Exception:
            logger.exception("Failed to query insights")
            return []

    def acknowledge(self, insight_id: int):
        try:
            with engine.connect() as conn:
                conn.execute(text("UPDATE insight SET acknowledged = 1 WHERE id = :id"), {"id": insight_id})
                conn.commit()
        except Exception:
            logger.exception("Failed to acknowledge insight")
