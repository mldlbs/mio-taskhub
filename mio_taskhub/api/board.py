from datetime import timezone

from fastapi import APIRouter, Depends, Query
from sqlmodel import Session, col, func, select

from mio_taskhub.db import get_session
from mio_taskhub.dependency import dependency_satisfied, task_deps
from mio_taskhub.heartbeat import DEFAULT_TIMEOUT_SECONDS
from mio_taskhub.hierarchy import claimable_task_clause
from mio_taskhub.models import Run, RunState, Task, TaskEvent, TaskStage, TaskState
from mio_taskhub.utils import _now
from mio_taskhub.workflow.state_machine import (
    Stage as M1Stage,
)
from mio_taskhub.workflow.state_machine import (
    State,
    is_terminal,
)

router = APIRouter(prefix="/board", tags=["board"])


def _stage(v):
    return v.value if not isinstance(v, str) else v


def _to_utc(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _count_by_stage(tasks):
    counts = {s.value: 0 for s in TaskStage}
    for t in tasks:
        counts[_stage(t.stage)] += 1
    return counts


def _counts_by_stage_db(db: Session) -> dict:
    """阶段计数：SQL 侧聚合（任务 613bc0ca · FR-3）。

    原实现先把**全表 Task 实体**载入内存（2040 行 = 162.6ms）再在 Python 侧计数。
    改为 `group by stage` 让 SQLite 直接出计数（实测 5.9ms）。
    输出结构与 `_count_by_stage` **逐项一致**——TC-4 用同一份数据比对两个函数
    的输出，不允许"差不多"。
    """
    counts = {s.value: 0 for s in TaskStage}
    rows = db.exec(select(Task.stage, func.count()).group_by(Task.stage)).all()
    for st, n in rows:
        counts[_stage(st)] += n
    return counts


def _alert_candidates(db: Session) -> list:
    """告警检查的候选任务集（任务 613bc0ca · FR-4）。

    原实现把**全表 Task 实体**喂给 `_check_alerts`，而该函数实际只会用到三类：
      - 逾期检查：有 due_at 且状态非终态的任务；
      - 依赖阻塞检查：stage ∈ {brainstorming, design, planning} 的任务；
      - READY 依赖盲区检查：state=queued 且 stage=ready 的任务。
    之外的行在函数内部会被各自的 if 直接过滤掉，**因此先在 SQL 侧收窄是等价的**，
    但把"全表 ORM 加载"换成 ~40 行的定点查询（实测 162.6ms → 个位数 ms）。
    """
    return list(db.exec(
        select(Task).where(
            (col(Task.stage).in_([TaskStage.BRAINSTORMING, TaskStage.DESIGN,
                             TaskStage.PLANNING, TaskStage.READY]))
            | ((col(Task.due_at).isnot(None))
               & (col(Task.state).notin_([TaskState.COMPLETED, TaskState.CANCELLED])))
        )
    ).all())


def _ready_queue(db, now):
    rows = db.exec(
        select(Task).where(
            Task.state == TaskState.QUEUED,
            Task.stage == TaskStage.READY,
            # P2a：主任务不是可领取单元，不出现在待领取队列。
            claimable_task_clause(),
        )
        .order_by(Task.priority.desc(), Task.created_at.asc())
    ).all()
    queue = []
    for t in rows:
        run_at = _to_utc(t.run_at)
        if t.schedule_type == "once" and run_at and run_at > now:
            continue
        queue.append({
            "id": t.id, "title": t.title, "priority": t.priority,
            "target_agent_type": t.target_agent_type, "project": t.project,
            "due_at": _to_utc(t.due_at).isoformat() if t.due_at else None,
            "created_at": t.created_at.isoformat(),
        })
    return queue


def _running_tasks(db, agent):
    active = db.exec(
        select(Run).where(Run.state.in_([RunState.CLAIMED, RunState.RUNNING]))
    ).all()
    running = []
    for r in active:
        t = db.get(Task, r.task_id)
        if not t:
            continue
        if agent and r.agent_name != agent:
            continue
        running.append({
            "task_id": t.id, "title": t.title, "stage": _stage(t.stage),
            "claimed_by": r.agent_name, "run_id": r.id, "progress": r.progress,
            "heartbeat_at": _to_utc(r.last_heartbeat).isoformat() if r.last_heartbeat else None,
        })
    return running, active


def _check_alerts(db, tasks, active, now):
    alerts = []
    # 心跳超时
    for r in active:
        t = db.get(Task, r.task_id) if hasattr(r, 'task_id') else None
        if not t:
            continue
        timeout_sec = (t.timeout_min * 60) if t.timeout_min else DEFAULT_TIMEOUT_SECONDS
        last = _to_utc(r.last_heartbeat) or _to_utc(r.started_at)
        if last and (now - last).total_seconds() > timeout_sec:
            alerts.append({
                "level": "warning",
                "message": f"任务「{t.title}」心跳超时（{timeout_sec // 60} 分钟未上报），将被重置重领",
            })
    # 超截止时间
    overdue = [
        t for t in tasks
        if t.due_at and t.state not in (TaskState.COMPLETED, TaskState.CANCELLED)
        and (_to_utc(t.due_at) < now)
    ]
    overdue.sort(key=lambda t: t.due_at)
    for t in overdue[:5]:
        alerts.append({"level": "warning", "message": f"任务「{t.title}」已超截止时间"})
    # 依赖阻塞
    for t in tasks:
        deps = task_deps(t)
        if not deps:
            continue
        stage_v = _stage(t.stage)
        if stage_v not in ("brainstorming", "design", "planning"):
            continue
        prereqs = [db.get(Task, d) for d in deps if d]
        blocked = [p for p in prereqs if p is not None and is_terminal(p)
                   and not dependency_satisfied(p)]
        if blocked:
            alerts.append({
                "level": "warning",
                "message": f"任务「{t.title}」（{t.id}）依赖阻塞（前置「{blocked[0].title}」已取消/失败），无法放行",
            })
    alerts.extend(_ready_dependency_alerts(db, tasks))
    return alerts, overdue


def _ready_dependency_alerts(db, tasks):
    """READY 阶段的依赖盲区告警（2026-10-07）。

    既有告警只覆盖 `stage ∈ {brainstorming, design, planning}`——依赖未满足时
    `_release_dependencies` 不放行，逻辑成立。但**已经 READY 的任务不受任何门控**：
    `claim.py:68` 与 `background.py:389` 的候选查询都只判
    `state==QUEUED and stage==READY`，**不检查 `depends_on`**，因此前置未完成的
    任务同样能被领走（隔离库实测：前置 queued 时 claim 返回 200）。

    本函数**只做可见性，不改行为**：把两类问题暴露出来——
      1. 死结：前置已 CANCELLED/FAILED → 该链**永远**不会被 release
      2. 越级：前置仍在进行 → 随时可能被提前领走
    """
    out = []
    for t in tasks:
        if t.state != TaskState.QUEUED or _stage(t.stage) != "ready":
            continue
        deps = task_deps(t)
        if not deps:
            continue
        prereqs = [db.get(Task, d) for d in deps if d]
        dead = [p for p in prereqs if p is not None and is_terminal(p)
                and not dependency_satisfied(p)]
        if dead:
            out.append({
                "level": "warning",
                "message": (f"任务「{t.title}」（{t.id}）已READY 但依赖死结"
                            f"（前置「{dead[0].title}」{dead[0].state.value}）"
                            f"—— 该依赖链永远不会放行，需人工取消本任务"),
            })
            continue
        pending = [p for p in prereqs if p is not None and not dependency_satisfied(p)]
        if pending:
            out.append({
                "level": "info",
                "message": (f"任务「{t.title}」（{t.id}）已 READY 但前置"
                            f"「{pending[0].title}」未完成—— READ 阶段无依赖门控，"
                            f"可能被提前领走"),
            })
    return out


def _recent_done(db):
    # FR-3/FR-4：原实现载入**全部 finished Run**（5258 行 = 179ms）再排序取前 5。
    # 改为 join + limit 5：筛选集合完全等价（run 已 finished 且其 task 已 COMPLETED），
    # 排序键同为 finished_at 降序，且省掉了逐条 db.get(Task) 的 N+1。
    rows = db.exec(
        select(Run.task_id, Run.finished_at, Task.title)
        .join(Task, Task.id == Run.task_id)
        .where(Run.state == RunState.FINISHED,
               Run.finished_at.isnot(None),
               Task.state == TaskState.COMPLETED)
        .order_by(Run.finished_at.desc())
        .limit(5)
    ).all()
    return [{
        "id": r.task_id, "title": r.title,
        "completed_at": _to_utc(r.finished_at).isoformat() if r.finished_at else None,
    } for r in rows]


def _next_steps(ready_queue, overdue, running):
    steps = []
    if ready_queue:
        top = max(ready_queue, key=lambda x: x["priority"])
        steps.append(f"有 {len(ready_queue)} 个待领取任务，最高优先级 {top['priority']}：「{top['title']}」")
    if overdue:
        steps.append(f"有 {len(overdue)} 个任务超过截止时间未完成，建议优先处理")
    if running:
        steps.append(f"有 {len(running)} 个任务执行中，请持续关注心跳")
    if not steps:
        steps.append("当前无待办任务，可创建新任务")
    return steps


def _delivery_quality(db: Session) -> dict:
    """交付质量统计（任务 28f8fceb FR-4）：**只看，不参与任何判定**。

    聚合「agent 自报里到底有没有写测试证据」，让人能看见趋势。
    数据来源是 `Run.result` 文本 —— 即agent 自己写的，不是我们推断的。

    设计约束（重要）：
    - **纯统计**：不产生任何门控，不影响任何流程；
    - 只做比例统计，不给单个任务打分、不做优劣评判；
    - 样本太小时比例不可靠，故带 `sample_size`，由消费方决定是否展示。
    """
    from mio_taskhub.api.task_lessons import _TEST_PATTERNS
    patterns = tuple(p.lower() for p in _TEST_PATTERNS)

    # 只统计「跑完且成功」的 run —— 中断的 run 没资格参与交付质量统计
    rows = db.exec(
        select(Run)
        .where(Run.state == RunState.FINISHED)
        .order_by(col(Run.finished_at).desc())
        .limit(200)
    ).all()

    total = 0
    with_test = 0
    with_files = 0
    for r in rows:
        text = (r.result or "").strip()
        if not text:
            continue
        total += 1
        low = text.lower()
        if any(p in low for p in patterns):
            with_test += 1
        # 粗判是否列出了改动文件（出现路径形态的词）
        if any(k in text for k in ("修改文件", "新增文件", "改动文件", "文件：")):
            with_files += 1

    def pct(n):
        return round(n * 100.0 / total, 1) if total else 0.0

    return {
        # 样本量：小于 5 时比例基本没有参考价值，消费方宜提示「样本不足」
        "sample_size": total,
        "scanned_runs": len(rows),
        "self_reported_test_evidence": with_test,
        "self_reported_files": with_files,
        "test_evidence_rate": pct(with_test),
        "files_mentioned_rate": pct(with_files),
        "note": ("比例来自 agent 自报文本，仅供观察趋势，不参与任何流程判定；"
                 "sample_size < 5 时比例不稳定。"),
    }


@router.get("/summary")
def board_summary(agent: str | None = Query(None), db: Session = Depends(get_session)):
    """返回对话友好看板汇总：各阶段计数、待领取、执行中、告警、最近完成与下一步建议。"""
    now = _now()
    # FR-3：阶段计数改 SQL 聚合，不再全表加载 Task 实体（实测 318ms → 个位数 ms）。
    # FR-4：告警只加载候选任务（~40 行），不再把全表实体喂给 _check_alerts。
    # 注：`_count_by_stage` 保留为**对照实现**，TC-4 用它与 SQL 聚合逐项比对。
    counts = _counts_by_stage_db(db)
    candidates = _alert_candidates(db)
    ready_queue = _ready_queue(db, now)
    running, active = _running_tasks(db, agent)
    alerts, overdue = _check_alerts(db, candidates, active, now)
    recent_done = _recent_done(db)
    next_steps = _next_steps(ready_queue, overdue, running)

    return {
        "updated_at": now.isoformat(),
        "counts": counts,
        "ready_queue": ready_queue,
        "running": running,
        "alerts": alerts,
        "recent_done": recent_done,
        "next_steps": next_steps,
        # 交付质量观察指标（纯统计，不参与判定；任务 28f8fceb FR-4）
        "delivery_quality": _delivery_quality(db),
    }


@router.get("/overview")
def stats_overview(db: Session = Depends(get_session)):
    """返回 M1 统计概览：composite counts、by_state、by_stage、事件分布。"""
    from mio_taskhub.workflow.transitions import _orm_to_status_stage, _orm_to_status_state

    tasks = db.exec(select(Task)).all()

    # composite counts
    composite_counts = {}
    by_state = {s.value: 0 for s in State}
    by_stage = {s.value: 0 for s in M1Stage}
    by_stage["cancelled"] = 0
    for t in tasks:
        cur_s = t.state if isinstance(t.state, TaskState) else TaskState(t.state)
        cur_st = t.stage if isinstance(t.stage, TaskStage) else TaskStage(t.stage)
        s = _orm_to_status_state(cur_s)
        st = _orm_to_status_stage(cur_st)
        key = f"{s.value},{st.value}"
        composite_counts[key] = composite_counts.get(key, 0) + 1
        by_state[s.value] += 1
        by_stage["cancelled" if cur_st == TaskStage.CANCELLED else st.value] += 1

    # task_events 统计
    all_events = db.exec(select(TaskEvent)).all()
    events_count = len(all_events)
    event_by_type = {}
    for e in all_events:
        event_by_type[e.event_type] = event_by_type.get(e.event_type, 0) + 1

    return {
        "composite_counts": composite_counts,
        "by_state": by_state,
        "by_stage": by_stage,
        "task_events_count": events_count,
        "event_by_type": event_by_type,
        "total_tasks": len(tasks),
        # 交付质量观察指标（纯统计，不参与判定；任务 28f8fceb FR-4）
        "delivery_quality": _delivery_quality(db),
    }


@router.get("/diff-gate-stats")
def diff_gate_stats(db: Session = Depends(get_session)):
    """窄门禁的灰度观察指标（2026-10-21 冻结项的配套观测，任务 d468e633）。

    用途：支撑决策 §1 验收第 4 条「能指着一例：它拦下了一次我本会放过的假完成」
    与 §5 复审条件「窄门禁频繁误伤合法完成 → 回退为仅标注」。

    **纯只读统计，不参与任何流程判定**（与 `_delivery_quality` 同性质）。
    指标定义见 `docs/taskhub/diff-gate-grayscale-log.md`：
      M1 零改动提交被拦次数（rejections > 0 的 run 数）
      M2 其中「本会放过的假完成」—— 需人工回看，此处只给待回看清单
      M3 合法完成被误拒次数 —— 由人工判定，统计侧给「被拒后放行」作为疑似误拒信号
      M5 判定原因分布 —— 「大量 collect_failed」说明采集有问题而非判据有问题
    """
    from mio_taskhub.diff_gate import gate_mode

    runs = db.exec(select(Run)).all()
    by_reason: dict = {}
    blocked_runs = []
    suspected_false_positive = []
    warned_runs = 0
    skipped_runs = 0
    unjudged = 0

    for r in runs:
        summary = getattr(r, "diff_summary", None)
        if not summary:
            unjudged += 1
            continue
        reason = summary.get("reason") or "unknown"
        by_reason[reason] = by_reason.get(reason, 0) + 1
        rej = int(getattr(r, "rejections", 0) or 0)
        if rej > 0:
            blocked_runs.append({
                "run_id": r.id, "task_id": r.task_id,
                "agent_name": r.agent_name,
                "rejections": rej,
                "state": r.state.value if not isinstance(r.state, str) else r.state,
                "exit_code": r.exit_code,
                "finished_at": _to_utc(r.finished_at).isoformat() if r.finished_at else None,
                "annotation": next(
                    (a for a in (getattr(r, "annotations", None) or [])
                     if a.get("level") == "block"), None),
            })
        if reason == "empty_diff_warn":
            warned_runs += 1
        elif reason.startswith(("gate_off", "no_", "task_", "collect_", "concurrent_")):
            skipped_runs += 1
        # 疑似误拒信号：被拒过、但后来同一个 run 又成功完成（rejections>0 且 exit_code==0）
        if rej > 0 and r.exit_code == 0:
            suspected_false_positive.append({
                "run_id": r.id, "task_id": r.task_id, "rejections": rej,
            })

    return {
        "mode": gate_mode(),
        "scanned_runs": len(runs),
        "judged_runs": len(runs) - unjudged,
        "unjudged_runs": unjudged,
        "by_reason": by_reason,
        "blocked_run_count": len(blocked_runs),
        "blocked_runs": blocked_runs[:50],
        "warned_run_count": warned_runs,
        "skipped_run_count": skipped_runs,
        "suspected_false_positive_count": len(suspected_false_positive),
        "suspected_false_positive": suspected_false_positive[:50],
        "note": ("M2「本会放过的假完成」与 M3「合法完成被误拒」需人工回看判断，"
                 "统计侧只能给疑似清单；mode 为 warn 时不会产生拦截记录，"
                 "blocked_run_count 为 0 属正常。"),
    }
