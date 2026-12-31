import json
import os
import secrets
import uuid
from datetime import timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlmodel import Session, col, select

from mio_taskhub import path_guard
from mio_taskhub.api.claim import claim_for
from mio_taskhub.api.task_helpers import check_cycle, parse_dt, validate_depends
from mio_taskhub.db import get_session
from mio_taskhub.dependency import dependencies_satisfied, normalize_depends, task_deps
from mio_taskhub.doc_paths import merge_doc_paths
from mio_taskhub.events import emit_event
from mio_taskhub.hierarchy import (
    ROLE_CHILD,
    ROLE_LEAF,
    ROLE_MAIN,
    hierarchy_enabled,
    normalize_role,
    validate_child_parent,
    validate_enabled,
)
from mio_taskhub.models import (
    Agent,
    Discussion,
    DiscussionMessage,
    GitRef,
    HistoryEvent,
    Run,
    RunState,
    Subtask,
    Task,
    TaskStage,
    TaskState,
)
from mio_taskhub.utils import _now

router = APIRouter(prefix="/tasks", tags=["tasks"])

# reaper 回收 run 时写入的 result 取值（background._on_timeout）。命中即为「系统回收、
# 未提交结果」——区别于 agent 自己 submit 的结论。UI 据此标注，不用改 schema。
_REAP_RESULTS = {
    "heartbeat timeout": "heartbeat_timeout",
    "agent offline": "agent_offline",
    "never started (no heartbeat)": "never_started",
}

# 能**关掉**质量门控的字段（F-006）。它们不是普通属性：置真就少一道门，
# 因此单独要求管理员确认，而不是把整个 PATCH 变成管理员端点。
# 只保护「置为真」这一侧：把豁免改回 false 是收紧，不该拦。
# `gate_tier` 不在此列——显式降级已强制给 reason 并落 task_gate_tier_changed 事件。
GATE_EXEMPT_FIELDS = ("doc_gate_exempt", "diff_gate_exempt")

# F-004：PATCH 里能改动「任务执行边界」的字段。改 workspace / files / deliverables
# 等于改 agent 的落盘范围，改 target_agent_type / depends_on 等于改调度与拓扑，
# 不能由执行任务的主体自助完成（update_task 此前没有任何主体校验）。
# 只挂在 PATCH：POST /tasks 仍需允许 agent 带初始 workspace（path_guard 兜底）。
# gate_tier 不在此列——显式降级已强制 gate_tier_reason 并落 task_gate_tier_changed 事件。
ADMIN_TASK_FIELDS = frozenset({
    "workspace", "files", "deliverables", "target_agent_type", "depends_on",
})

_FALSY = {"", "0", "false", "no", "off", "none", "null"}


def _wants_exempt(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() not in _FALSY
    return bool(v)


def _guard_admin_fields(request: Request, body: dict, *, task_fields: bool = True) -> None:
    """字段级管理面校验（F-004 + F-006，单一判定逻辑）。

    - `task_fields=True`（update_task）：body 出现 ADMIN_TASK_FIELDS 任一字段，
      或把门控豁免置真，都要求 `admin_ok`；否则 403。
    - `task_fields=False`（create_task / 兼容包装）：只校验门控豁免置真，
      POST 不做字段级管理面校验。

    门控豁免置真的 code 保持 `admin.required_for_gate_fields`（兼容既有用例），
    优先级高于 `admin.required_for_task_fields`。
    """
    body = body or {}
    touched_exempt = [f for f in GATE_EXEMPT_FIELDS if _wants_exempt(body.get(f))]
    touched_admin = sorted(f for f in ADMIN_TASK_FIELDS if f in body) if task_fields else []
    if not touched_exempt and not touched_admin:
        return
    from mio_taskhub.admin_guard import admin_ok
    if admin_ok(request):
        return
    if touched_exempt:
        raise HTTPException(403, detail={
            "code": "admin.required_for_gate_fields",
            "message": (f"把 {', '.join(touched_exempt)} 置为真会关掉质量门控，需要管理面凭据："
                        "未配置 MIO_TASKHUB_ADMIN_TOKEN 时请带 X-TaskHub-Admin: 1；"
                        "配置了之后请带 X-TaskHub-Admin-Token（--auth 的 Bearer 不是管理员凭据）。"),
            "fields": touched_exempt,
        })
    raise HTTPException(403, detail={
        "code": "admin.required_for_task_fields",
        "message": ("修改任务执行边界字段需要管理面凭据：未配置 MIO_TASKHUB_ADMIN_TOKEN 时"
                    "请带 X-TaskHub-Admin: 1；配置了之后请带 X-TaskHub-Admin-Token"
                    "（--auth 的 Bearer 只是 API 访问凭据，不是管理员凭据）。"),
        "fields": touched_admin,
    })


def _guard_gate_fields(request: Request, body: dict) -> None:
    """兼容包装：create_task 只校验门控豁免，不拦 ADMIN_TASK_FIELDS。

    判定仍走 `_guard_admin_fields`，不留两套逻辑。
    """
    return _guard_admin_fields(request, body, task_fields=False)


@router.post("", response_model=dict)
def create_task(body: dict, request: Request, db: Session = Depends(get_session)):  # noqa: C901, PLR0912
    # POST 只拦「门控豁免置真」；ADMIN_TASK_FIELDS 不拦，agent 要能带初始 workspace
    # 建单（路径合法性由 path_guard.workspace_error 兜底）。F-004 只收紧 PATCH。
    _guard_gate_fields(request, body)
    due_at = parse_dt(body.get("due_at"), "due_at")
    run_at = parse_dt(body.get("run_at"), "run_at")
    parent_id = (body.get("parent_id") or "").strip() or None
    requested_role = (body.get("role") or "").strip().lower() or None
    complexity = str(body.get("complexity") or "").strip().upper() or None
    if complexity and complexity not in ("S", "M", "L"):
        raise HTTPException(400, "complexity must be S/M/L or omitted")
    if validate_enabled() and (parent_id or requested_role in (ROLE_CHILD, ROLE_MAIN)):
        raise HTTPException(400, detail={
            "code": "decompose.child_create_forbidden",
            "message": "child tasks can only be created by decompose/apply",
            "refs": [],
        })
    # 子任务必须 ready：未显式给 stage 时，带 parent_id 的建单默认 ready。
    stage_val = body.get("stage") or ("ready" if parent_id else "brainstorming")
    try:
        stage = TaskStage(stage_val)
    except ValueError:
        raise HTTPException(400, f"invalid stage: {stage_val}") from None
    if stage in (TaskStage.DONE, TaskStage.CANCELLED):
        raise HTTPException(400, detail={
            "code": "gate.invalid_initial_stage",
            "message": "task cannot be created directly in done/cancelled",
        })
    if stage == TaskStage.REVIEW:
        raise HTTPException(422, detail={
            "code": "gate.review_requires_transition",
            "message": "task cannot be created directly in review; "
                       "use a legal stage transition",
        })

    # P2a 任务层级：parent_id 只能指向一个存在的顶层任务；子任务必须 ready。
    # P2b 起上面的 validate_enabled 分支已拒绝直接建子任务，这里仅保留 P2a 引导路径。
    parent = None
    if parent_id:
        if not hierarchy_enabled():
            raise HTTPException(
                400, "hierarchy disabled (set MIO_DECOMPOSE_STAGE=hierarchy)")
        if requested_role not in (None, ROLE_CHILD):
            raise HTTPException(400, "child role must be 'child'")
        if stage != TaskStage.READY:
            raise HTTPException(422, "child stage must be ready")
        try:
            parent = validate_child_parent(db, parent_id)
        except ValueError as exc:
            code = str(exc)
            status = 404 if code == "parent_not_found" else 409 if code == "parent_terminal" else 422
            raise HTTPException(status, f"invalid parent: {code}") from exc
        active = db.exec(
            select(Run).where(
                Run.task_id == parent_id,
                col(Run.state).in_([RunState.CLAIMED, RunState.RUNNING]),
            )
        ).first()
        if active:
            raise HTTPException(409, "invalid parent: parent_busy")
        role = ROLE_CHILD
    else:
        if requested_role not in (None, ROLE_LEAF):
            raise HTTPException(
                400, "role=main can only be created by decomposition")
        role = ROLE_LEAF
    # kind -> path 映射；spec_path / plan_path 仍可传，会并入 doc_paths
    doc_paths = merge_doc_paths({}, body.get("doc_paths"))
    _spec = (body.get("spec_path") or "").strip()
    _plan = (body.get("plan_path") or "").strip()
    if _spec:
        doc_paths["spec"] = _spec
    if _plan:
        doc_paths["plan"] = _plan
    # 2026-11-07 安全修复（P0-3）：workspace 不能是盘根/主目录/系统目录，否则 `PUT /doc`
    # 的写入范围跟着失控。
    _ws = (body.get("workspace") or "").strip()
    _ws_err = path_guard.workspace_error(_ws)
    if _ws_err:
        raise HTTPException(400, _ws_err)
    t = Task(
        id=str(uuid.uuid4())[:8],
        title=body.get("title", ""),
        description=body.get("description", ""),
        target_agent_type=body.get("target_agent_type"),
        fallback_after=body.get("fallback_after"),
        priority=body.get("priority", 0),
        schedule_type=body.get("schedule_type", "once"),
        run_at=run_at,
        cron_expr=body.get("cron_expr"),
        est_duration_min=body.get("est_duration_min", 30),
        depends_on=normalize_depends(body.get("depends_on")),
        max_retries=body.get("max_retries", 3),
        acceptance_criteria=body.get("acceptance_criteria", ""),
        due_at=due_at,
        labels=body.get("labels", []),
        project=body.get("project", ""),
        workspace=_ws,
        files=body.get("files", []),
        deliverables=body.get("deliverables", []),
        spec_path=_spec or None,
        plan_path=_plan or None,
        doc_paths=doc_paths,
        stage=stage,
        # FR-1：默认 False —— 存量与新建任务都默认走既有派单，行为不变
        grab_mode=bool(body.get("grab_mode", False)),
        # 2026-10-10 审计 P0-1：默认 False = 新建任务受文档链门控约束
        # （requirement/spec/api 需 approved 才能进 design，plan 需 approved 才能进 planning）。
        # 显式传 True 可豁免（如仅做代码改动、不走文档链的任务），但该值会被审计看到。
        doc_gate_exempt=bool(body.get("doc_gate_exempt", False)),
        parent_id=parent_id,
        role=role,
        complexity=complexity,
    )
    from mio_taskhub.completion_gate import TIER_ORDER, infer_tier
    inferred, infer_reason = infer_tier(t)
    requested_tier = str(body.get("gate_tier") or "").strip().lower() or None
    if requested_tier:
        if requested_tier not in TIER_ORDER:
            raise HTTPException(400, "gate_tier must be light/standard/high")
        if TIER_ORDER[requested_tier] < TIER_ORDER[inferred]:
            if not str(body.get("gate_tier_reason") or "").strip():
                raise HTTPException(400, detail={
                    "code": "gate.tier_downgrade_reason_required",
                    "message": "explicit tier downgrade requires gate_tier_reason",
                })
            t.gate_tier, t.gate_tier_reason = requested_tier, str(body["gate_tier_reason"]).strip()
        else:
            t.gate_tier, t.gate_tier_reason = requested_tier, (
                str(body.get("gate_tier_reason") or "").strip() or "explicit")
    else:
        t.gate_tier, t.gate_tier_reason = inferred, infer_reason
    validate_depends(t, db)
    check_cycle(t, db)
    db.add(t)
    if parent is not None:
        parent.role = ROLE_MAIN
        db.add(parent)
    emit_event(db, type="task_created", entity="task", entity_id=t.id,
                       payload={"title": t.title, "stage": t.stage.value,
                                "parent_id": parent_id, "role": role})
    db.commit()
    db.refresh(t)
    return {
        "id": t.id, "title": t.title, "state": t.state.value,
        "priority": t.priority, "created_at": t.created_at.isoformat(),
        "depends_on": task_deps(t), "idea_id": t.idea_id,
        "fallback_after": t.fallback_after,
        "grab_mode": bool(t.grab_mode),
        "doc_gate_exempt": bool(t.doc_gate_exempt),
        "parent_id": t.parent_id,
        "role": normalize_role(t),
        "complexity": t.complexity,
        "gate_tier": t.gate_tier,
        "gate_tier_reason": t.gate_tier_reason,
    }

# ── 列表端点列投影（任务 613bc0ca · FR-1/FR-2/FR-8）────────────────────
# 背景：原实现 `select(Task)` 会把 Task 的 6 个 JSON 列全部反序列化
#   （labels / depends_on / files / deliverables / doc_paths / doc_statuses），
#   其中 **4 个（files / deliverables / doc_paths / doc_statuses）在响应里根本不出现**。
#   实测 2039 行：全表 162.6ms → 投影 39.6ms（4.1×）；响应体 988KB → ~150KB。
#
# **约束**：投影字段必须与下方响应 dict 实际用到的字段**一一对应**——
#   少一个 → 响应缺字段（破坏契约，由 TC-2 字段级 diff 兜底）；
#   多一个 → 白白反序列化，白费本次优化。
#   改响应字段时**必须同步本清单**。
_TASK_LIST_COLUMNS = (
    Task.id, Task.title, Task.state, Task.stage, Task.priority,
    Task.target_agent_type, Task.fallback_after, Task.grab_mode,
    Task.doc_gate_exempt, Task.depends_on, Task.idea_id, Task.parent_id,
    Task.role, Task.complexity, Task.gate_tier, Task.completion_run_id,
    Task.est_duration_min, Task.task_kind, Task.created_at,
    Task.project, Task.workspace, Task.labels,
)


@router.get("", response_model=list)
def list_tasks(state: str | None = None, agent_type: str | None = None, stage: str | None = None,
               cancelled: bool = False, db: Session = Depends(get_session)):
    # 列投影：只取响应用得到的列（见 _TASK_LIST_COLUMNS 注释）。
    # 过滤条件仍用 ORM 表达式拼装，语义与改动前完全一致。
    q = select(*_TASK_LIST_COLUMNS)
    if not cancelled:
        q = q.where(Task.state != TaskState.CANCELLED)
    if state:
        ts = None
        try:
            ts = TaskState[state.upper()]
        except KeyError:
            try:
                ts = TaskState(state)
            except ValueError:
                ts = None
        if ts is None:
            # 2026-11-07：此前非法 state 被静默忽略（200 + 全量结果），与 stage 的 500 语义分叉
            raise HTTPException(400, detail={
                "code": "task.invalid_state",
                "message": f"invalid state: {state}",
            })
        q = q.where(Task.state == ts)
    if stage:
        try:
            _stage = TaskStage(stage)
        except ValueError:
            # 2026-11-07：此前 ValueError 直接冒成 500
            raise HTTPException(400, detail={
                "code": "task.invalid_stage",
                "message": f"invalid stage: {stage}",
            }) from None
        q = q.where(Task.stage == _stage)
    if agent_type:
        q = q.where((Task.target_agent_type == agent_type) | (col(Task.target_agent_type).is_(None)))
    rows = db.exec(q).all()
    return [
        {"id": r.id, "title": r.title, "state": r.state.value, "stage": r.stage.value,
         "priority": r.priority, "target_agent_type": r.target_agent_type,
         "fallback_after": r.fallback_after,
         "grab_mode": bool(r.grab_mode),
         "doc_gate_exempt": bool(getattr(r, "doc_gate_exempt", False)),
         "depends_on": task_deps(r), "idea_id": r.idea_id,
         "parent_id": r.parent_id, "role": normalize_role(r),
         "complexity": r.complexity,
         "gate_tier": getattr(r, "gate_tier", "light"),
         "completion_run_id": getattr(r, "completion_run_id", ""),
         "est_duration_min": r.est_duration_min,
         # 统计口径需要：区分任务来源（如已冻结的 idea 评审）与创建时间
         "task_kind": r.task_kind.value if hasattr(r.task_kind, "value") else str(r.task_kind),
         "created_at": r.created_at.isoformat() if r.created_at else None,
         "project": r.project, "workspace": r.workspace,
         "labels": list(r.labels or [])}
        for r in rows
    ]

def _json_value(value):
    if not value:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _children_payload(task_id: str, db: Session) -> dict:
    """父子关系查询（P2a）：子任务列表 + 进度，只读。"""
    rows = db.exec(
        select(Task).where(Task.parent_id == task_id).order_by(col(Task.created_at).asc())
    ).all()
    children = []
    done = 0
    for r in rows:
        stage = r.stage.value if not isinstance(r.stage, str) else r.stage
        if stage == TaskStage.DONE.value:
            done += 1
        children.append({
            "id": r.id, "title": r.title, "state": r.state.value,
            "stage": stage, "role": normalize_role(r),
        })
    return {
        "children": children,
        "children_total": len(children),
        "children_done": done,
    }


def _task_detail(t: Task, db: Session) -> dict:
    subtasks = db.exec(select(Subtask).where(Subtask.task_id == t.id).order_by(col(Subtask.order))).all()
    gitrefs = db.exec(select(GitRef).where(GitRef.task_id == t.id)).all()
    history = db.exec(select(HistoryEvent).where(HistoryEvent.task_id == t.id).order_by(col(HistoryEvent.at))).all()
    discussions = db.exec(select(Discussion).where(Discussion.task_id == t.id)).all()
    runs = db.exec(select(Run).where(Run.task_id == t.id).order_by(col(Run.started_at).desc())).all()
    def _fmt(dt):
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    retry_countdown = None
    retry_backoff = None
    if t.state == TaskState.RETRYING and t.retry_at:
        ra = t.retry_at
        if ra.tzinfo is None:
            ra = ra.replace(tzinfo=timezone.utc)
        now = _now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        retry_countdown = max(0, int((ra - now).total_seconds()))
        try:
            retry_backoff = float((2 ** max(1, t.attempt)) * 2.0)
        except Exception:
            retry_backoff = None
    # T3.1 用户可读诊断：分析最近失败 run 的 result 字段，给出 actionable 提示
    diagnostic_hint = None
    if t.state in (TaskState.FAILED, TaskState.RETRYING) and runs:
        last_run = runs[0]
        _res = (last_run.result or "").lower()
        if "agent offline" in _res or "never started" in _res:
            diagnostic_hint = (
                f"Agent '{last_run.agent_name}' 未响应（{last_run.result}）。"
                "可能原因：agent 进程崩溃、网络断开、或心跳间隔超过超时阈值。"
                "建议：检查 agent 日志、确认 agent 进程存活、或提高 MIO_TASKHUB_TIMEOUT_SECONDS。"
            )
        elif "heartbeat timeout" in _res:
            diagnostic_hint = (
                f"Agent '{last_run.agent_name}' 心跳超时（{last_run.result}）。"
                "agent 曾上报进度但随后停止心跳。建议检查 agent 是否卡死或 OOM。"
            )
    return {
        "id": t.id, "title": t.title, "description": t.description, "state": t.state.value,
        "priority": t.priority, "target_agent_type": t.target_agent_type,
        "parent_id": t.parent_id, "role": normalize_role(t),
        "complexity": t.complexity,
        "decomposition": _json_value(t.decomposition),
        "context_package": _json_value(t.context_package),
        "gate_tier": t.gate_tier,
        "gate_tier_reason": t.gate_tier_reason,
        "deviations": list(t.deviations or []),
        "human_confirmed_at": _fmt(t.human_confirmed_at),
        "human_confirmed_by": t.human_confirmed_by,
        "human_confirm_note": t.human_confirm_note,
        "completion_run_id": t.completion_run_id,
        "completion_state": ("legacy_done" if (t.stage == TaskStage.DONE and not t.completion_run_id)
                             else ("completed" if t.completion_run_id else "pending")),
        **_children_payload(t.id or "", db),
        "schedule_type": t.schedule_type, "run_at": _fmt(t.run_at),
        "cron_expr": t.cron_expr, "est_duration_min": t.est_duration_min,
        "depends_on": task_deps(t), "max_retries": t.max_retries, "attempt": t.attempt,
        "retry_at": _fmt(t.retry_at), "retry_count": getattr(t, "retry_count", 0),
        "retry_countdown": retry_countdown, "retry_backoff_seconds": retry_backoff,
        "created_at": t.created_at.isoformat(),
        "acceptance_criteria": t.acceptance_criteria,
        "due_at": _fmt(t.due_at),
        "idea_id": t.idea_id,
        "labels": t.labels, "project": t.project, "workspace": t.workspace,
        "files": t.files, "deliverables": t.deliverables,
        "stage": t.stage.value if not isinstance(t.stage, str) else t.stage,
        "spec_path": t.spec_path,
        "plan_path": t.plan_path,
        "grab_mode": bool(t.grab_mode),
        "doc_gate_exempt": bool(getattr(t, "doc_gate_exempt", False)),
        "diff_gate_exempt": bool(getattr(t, "diff_gate_exempt", False)),
        "diagnostic_hint": diagnostic_hint,
        "doc_paths": dict(t.doc_paths or {}),
        "doc_statuses": dict(getattr(t, "doc_statuses", None) or {}),
        "review_result": t.review_result,
        "fallback_after": t.fallback_after,
        "subtasks": [{"id": s.id, "order": s.order, "title": s.title, "status": s.status.value} for s in subtasks],
        "gitrefs": [{"id": g.id, "ref_type": g.ref_type.value, "value": g.value, "note": g.note} for g in gitrefs],
        "history": [{"id": h.id, "type": h.type, "payload": h.payload, "at": h.at.isoformat()} for h in history],
        "discussions": [{"id": d.id, "topic": d.topic, "agent": d.agent, "status": d.status,
                         "summary": d.summary, "conclusions": d.conclusions,
                         "stage": d.stage, "started_at": d.started_at.isoformat()} for d in discussions],
        "runs": [{
            "id": r.id, "agent_name": r.agent_name,
            "state": r.state.value if not isinstance(r.state, str) else r.state,
            "attempt": r.attempt, "progress": r.progress,
            "started_at": _fmt(r.started_at), "finished_at": _fmt(r.finished_at),
            "exit_code": r.exit_code, "result": r.result,
            # 非 null 表示这条 run 是系统回收的（心跳超时/掉线/从未启动），不是 agent 提交的结论。
            # 面板据此把「finished」显示成「系统回收 · 未提交结果」。
            "reap_reason": _REAP_RESULTS.get(str(r.result or "").strip()),
            # 窄门禁（d468e633 FR-11）：改动证据 / 标注 / 被拒次数。
            # diff_summary 未采集为 None（不是 {}）——「没采到」与「采到空」是两种状态。
            "diff_summary": getattr(r, "diff_summary", None),
            "annotations": list(getattr(r, "annotations", None) or []),
            "rejections": int(getattr(r, "rejections", 0) or 0),
        } for r in runs],
    }

@router.get("/status", response_model=dict)
def tasks_status_alias(agent: str | None = None, db: Session = Depends(get_session)):
    from mio_taskhub.api.board import board_summary as _bs
    return _bs(agent=agent, db=db)


@router.get("/{task_id}")
def get_task(task_id: str, db: Session = Depends(get_session)):
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "task not found")
    return _task_detail(t, db)


@router.get("/{task_id}/children")
def list_children(task_id: str, db: Session = Depends(get_session)):
    """列出子任务（P2a）：不存在父任务 -> 404；无子任务 -> 空列表。"""
    if db.get(Task, task_id) is None:
        raise HTTPException(404, "task not found")
    return {"parent_id": task_id, **_children_payload(task_id, db)}


@router.patch("/{task_id}")
def update_task(task_id: str, body: dict, request: Request,  # noqa: C901, PLR0912
                db: Session = Depends(get_session)):
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "task not found")
    # F-004：PATCH 首次引入主体校验——执行边界字段 + 门控豁免置真都要管理面凭据。
    _guard_admin_fields(request, body)
    old_tier = t.gate_tier
    editable = ["title", "description", "priority", "est_duration_min", "max_retries",
                "acceptance_criteria", "due_at", "labels", "project", "workspace",
                "files", "deliverables",
                "target_agent_type", "fallback_after", "depends_on",
                # FR-1：可改调度方式
                "grab_mode",
                # 2026-10-10 审计 P0-1：可显式开关文档链门控（豁免需可回溯，故暴露为字段）
                "doc_gate_exempt",
                # 窄门禁（d468e633 FR-10）：可显式豁免「声明成功但零改动」拦截
                "diff_gate_exempt"]
    for k in editable:
        if k in body:
            v = body[k]
            if k == "due_at":
                v = parse_dt(v, "due_at")
            if k in ("grab_mode", "doc_gate_exempt", "diff_gate_exempt"):
                v = bool(v)
            if k == "workspace":
                err = path_guard.workspace_error(str(v or ""))
                if err:
                    raise HTTPException(400, err)
            if k == "depends_on":
                t.depends_on = normalize_depends(v)
                validate_depends(t, db)
                check_cycle(t, db)
            else:
                setattr(t, k, v)
    # Phase 1：显式降级必须给 reason；files/labels 变化只升不降。
    if "gate_tier" in body:
        from mio_taskhub.completion_gate import TIER_ORDER
        new_tier = str(body.get("gate_tier") or "").strip().lower()
        if new_tier not in TIER_ORDER:
            raise HTTPException(400, "gate_tier must be light/standard/high")
        if TIER_ORDER[new_tier] < TIER_ORDER.get((t.gate_tier or "light").lower(), 0):
            reason = str(body.get("gate_tier_reason") or "").strip()
            if not reason:
                raise HTTPException(400, detail={
                    "code": "gate.tier_downgrade_reason_required",
                    "message": "explicit tier downgrade requires gate_tier_reason",
                })
            t.gate_tier, t.gate_tier_reason = new_tier, reason
            emit_event(db, type="task_gate_tier_changed", entity="task", entity_id=t.id,
                       payload={"from": old_tier, "to": new_tier,
                                "reason": reason})
        else:
            t.gate_tier = new_tier
            if body.get("gate_tier_reason"):
                t.gate_tier_reason = str(body["gate_tier_reason"]).strip()
    if "files" in body or "labels" in body:
        from mio_taskhub.completion_gate import upgrade_tier
        upgrade_tier(t)
    # 文档路径：doc_paths 为主，spec_path/plan_path 是兼容入口；显式传空 = 清除该类型
    dp_incoming = {}
    if isinstance(body.get("doc_paths"), dict):
        dp_incoming.update(body["doc_paths"])
    for legacy_key, kind in (("spec_path", "spec"), ("plan_path", "plan")):
        if legacy_key in body:
            dp_incoming[kind] = body[legacy_key]
    if dp_incoming:
        t.doc_paths = merge_doc_paths(t.doc_paths, dp_incoming)
        merged = t.doc_paths or {}
        for kind, legacy_key in (("spec", "spec_path"), ("plan", "plan_path")):
            if kind in dp_incoming:
                # 显式传入即以其为准（含清空），不走 doc_path_of 的旧列回退
                setattr(t, legacy_key, merged.get(kind, ""))
    db.add(t)
    emit_event(db, type="task_updated", entity="task", entity_id=t.id)
    db.commit()
    db.refresh(t)
    return _task_detail(t, db)

@router.post("/{task_id}/discussions")
def add_discussion(task_id: str, body: dict, db: Session = Depends(get_session)):
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "task not found")
    conclusions = body.get("conclusions", "")
    status = "closed" if conclusions else "open"
    stage = body.get("stage", "brainstorming")
    d = Discussion(task_id=task_id, topic=body.get("topic", ""), agent=body.get("agent", ""),
                   status=status, summary=body.get("summary", ""), conclusions=conclusions,
                   stage=stage, ended_at=_now() if status == "closed" else None)
    db.add(d)
    db.commit()
    db.refresh(d)
    for m in body.get("messages", []):
        db.add(DiscussionMessage(discussion_id=d.id, author=m.get("author", ""),
                                 role=m.get("role", "user"), content=m.get("content", "")))
    emit_event(db, type="discussion_created", entity="discussion", entity_id=d.id,
                       payload={"task_id": task_id})
    db.commit()
    return {"id": d.id, "task_id": d.task_id, "topic": d.topic, "agent": d.agent,
            "status": d.status, "summary": d.summary, "conclusions": d.conclusions,
            "stage": d.stage, "started_at": d.started_at.isoformat(),
            "ended_at": d.ended_at.isoformat() if d.ended_at else None,
            # P2（FR-18）：只增键；此路径仅创建 free 讨论（无 mode 入参）
            "mode": d.mode or "free", "roles": d.roles if isinstance(d.roles, list) else [],
            "review": d.review if isinstance(d.review, dict) else None,
            "prompt_snapshot": d.prompt_snapshot if isinstance(d.prompt_snapshot, dict) else None}

@router.get("/{task_id}/discussions")
def list_discussions(task_id: str, db: Session = Depends(get_session)):
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "task not found")
    rows = db.exec(select(Discussion).where(Discussion.task_id == task_id).order_by(col(Discussion.started_at))).all()
    out = []
    for d in rows:
        msgs = db.exec(select(DiscussionMessage).where(DiscussionMessage.discussion_id == d.id).order_by(col(DiscussionMessage.at))).all()
        out.append({
            "id": d.id, "topic": d.topic, "agent": d.agent, "status": d.status,
            "summary": d.summary, "conclusions": d.conclusions,
            "stage": d.stage, "started_at": d.started_at.isoformat(),
            "ended_at": d.ended_at.isoformat() if d.ended_at else None,
            # P2（FR-18）：只增键
            "mode": d.mode or "free", "roles": d.roles if isinstance(d.roles, list) else [],
            "review": d.review if isinstance(d.review, dict) else None,
            "prompt_snapshot": d.prompt_snapshot if isinstance(d.prompt_snapshot, dict) else None,
            "messages": [{"author": m.author, "role": m.role, "content": m.content,
                          "at": m.at.isoformat()} for m in msgs],
        })
    return {"task_id": task_id, "discussions": out}

@router.post("/claim")
def claim_task(agent: str = Query(...), agent_type: str = Query(None),  # noqa: C901, PLR0911, PLR0912
               task_id: str = Query(None), project: str = Query(None), workspace: str = Query(None),
               files: str = Query(None), project_scope: str = Query(None),
               run_token: str = Query(None),
               db: Session = Depends(get_session)):
    if task_id:
        t_probe = db.get(Task, task_id)
        if t_probe is not None and normalize_role(t_probe) != ROLE_MAIN:
            from mio_taskhub.completion_gate import build_readiness, claim_gate_mode
            if claim_gate_mode() == "block":
                readiness = build_readiness(db, t_probe)
                if not readiness["ready"]:
                    return JSONResponse(status_code=409, content={"detail": {
                        "code": "gate.doc_missing",
                        "message": "task is not ready for claim",
                        "missing": readiness["missing"],
                        "readiness": readiness,
                    }})
    existing = db.exec(
        select(Run).where(Run.agent_name == agent, col(Run.state).in_([RunState.CLAIMED, RunState.RUNNING]))
    ).first()
    if existing:
        # F-005 第 2 步：幂等续领的 per-run 凭据校验。
        # - 带 run_token：比对 sha256，匹配则回显（续领确认），不匹配 403；
        # - 不带：默认放行（兼容旧调用方，响应不含 run_token）；
        #   MIO_TASKHUB_RUN_TOKEN_REQUIRED=1 时强制 403（对无 hash 的旧 run 放行）。
        from mio_taskhub.api.runs import _run_token_required, run_token_hash
        token_hash = getattr(existing, "token_hash", None)
        if token_hash:
            if run_token:
                if not secrets.compare_digest(run_token_hash(run_token), token_hash):
                    return JSONResponse(status_code=403, content={"detail": {
                        "code": "run.token_mismatch",
                        "message": ("run_token 与 run %s 的凭据不匹配（幂等续领）。"
                                    "请使用首次 claim 响应返回的 run_token。" % existing.id),
                    }})
            elif _run_token_required():
                return JSONResponse(status_code=403, content={"detail": {
                    "code": "run.token_required",
                    "message": ("run %s 已启用强制 per-run 凭据"
                                "（MIO_TASKHUB_RUN_TOKEN_REQUIRED=1）：幂等续领必须带"
                                "run_token 参数（首次 claim 响应返回的值）。" % existing.id),
                }})
        from mio_taskhub.read_evidence import build_claim_context
        resp: dict[str, Any] = {"id": existing.id, "task_id": existing.task_id, "state": existing.state.value,
                                "agent_name": existing.agent_name}
        if token_hash and run_token and secrets.compare_digest(run_token_hash(run_token), token_hash):
            resp["run_token"] = run_token
        t_existing = db.get(Task, existing.task_id)
        if t_existing is not None:
            resp.update(build_claim_context(t_existing))
        # TH-01（FR-3）：幂等领取复用已有决策记录，不重复调用 route。
        try:
            from mio_taskhub.mio_bridge import get_route_decision, route_decision_view
            row = get_route_decision(db, existing.id or "")
            view = route_decision_view(row)
            resp["route"] = None if view is None else {
                "decision_id": view["decision_id"],
                "count": view["route_count"],
                "top_experience_id": view["top_experience_id"],
                "agent_health_best": view["agent_health_best"],
                "degraded_reason": view["degraded_reason"],
                "suggestion": None,
            }
        except Exception:
            resp["route"] = None
        return resp
    if not agent_type:
        ag = db.get(Agent, agent)
        if ag and ag.agent_type:
            agent_type = ag.agent_type
    run = claim_for(agent, db, agent_type, task_id, project_scope)
    # F-005 第 2 步：新 run 的明文凭据只在本次响应出现一次（Run 只存 sha256）。
    # 必须在 commit/refresh 前取走；run 为 None 的分支随后返回。
    plain_token = getattr(run, "_plain_token", None) if run is not None else None
    if run is None:
        db.rollback()
        # 领不到时必须说清「为什么」：此前统一返回空 204，客户端只能看到「没有可领取的任务」，
        # 而真实原因可能是 agent 被置 offline（心跳超时回收后 _mark_stale_agents 的连带结果）。
        ag = db.get(Agent, agent)
        ag_state = str(getattr(ag.status, "value", ag.status)) if ag is not None else None
        agent_blocked = ag is not None and ag_state != "online"
        agent_reject = None
        if agent_blocked and ag is not None:
            agent_reject = {
                "code": "claim.agent_not_online",
                "message": (f"agent「{agent}」当前状态是 {ag_state}，且此部署开启了严格模式"
                            "（MIO_CLAIM_REVIVE_OFFLINE_AGENT=0），非 online 的 agent 不允许领取。"),
                "agent": agent, "agent_status": ag_state,
                "last_heartbeat": (ag.last_heartbeat.isoformat() if ag.last_heartbeat else None),
                "hint": (f"两条路任选：① 调 POST /api/v1/agents/heartbeat {{\"name\": \"{agent}\"}} 置回 online；"
                         "② 去掉 MIO_CLAIM_REVIVE_OFFLINE_AGENT=0，之后 claim 会自动恢复 agent 状态。"),
            }
        if task_id:
            t = db.get(Task, task_id)
            if not t:
                return Response(status_code=404, content=f"task {task_id} not found")
            if normalize_role(t) == ROLE_MAIN:
                children = db.exec(select(Task).where(Task.parent_id == t.id)).all()
                incomplete = [c.id for c in children
                              if c.state != TaskState.COMPLETED
                              and getattr(c.stage, "value", c.stage) != "done"]
                if incomplete:
                    return JSONResponse(status_code=409, content={"detail": {
                        "code": "decompose.children_incomplete",
                        "message": "children are not all completed",
                        "refs": incomplete,
                    }})
                return JSONResponse(status_code=409, content={"detail": {
                    "code": "decompose.children_incomplete",
                    "message": "task is main; not claimable by a worker",
                    "refs": [],
                }})
            if agent_blocked:
                return JSONResponse(status_code=409, content={"detail": agent_reject})
            if t.state != TaskState.QUEUED:
                return JSONResponse(status_code=409, content={"detail": {
                    "code": "claim.task_not_queued",
                    "message": f"任务 {task_id} 当前状态是 {t.state.value}，不在排队（queued）中，无法领取。",
                    "state": t.state.value,
                    "hint": ("failed / retrying 会在退避到期后自动回队列（GET /tasks/{id} 的 retry_countdown "
                             "是剩余秒数）；要立刻重来用 POST /tasks/{id}/retry。"),
                }})
            if not dependencies_satisfied(db, t):
                return JSONResponse(status_code=409, content={"detail": {
                    "code": "claim.dependency_not_satisfied",
                    "message": f"任务 {task_id} 的依赖未全部满足，无法领取。",
                    "depends_on": task_deps(t),
                    "hint": "依赖满足判定为 state=completed 或 stage=done；缺失前置不会自动补建。",
                }})
            # 任务在排队、agent 在线，仍领不到 → 只剩就绪度门（claim_gate_mode=block）
            try:
                from mio_taskhub.completion_gate import build_readiness
                rd = build_readiness(db, t)
                missing = rd.get("missing")
            except Exception:
                missing = None
            return JSONResponse(status_code=409, content={"detail": {
                "code": "claim.not_ready",
                "message": (f"任务 {task_id} 在排队且 agent 在线，但就绪度检查未通过（claim 门控为 block 模式），"
                            "所以没有领取。"),
                "missing": missing,
                "hint": "缺口清单见 GET /tasks/{id}/readiness；补完或把 claim 门控改成 warn 后重试。",
            }})
        if agent_blocked:
            return Response(status_code=204, headers={"X-Claim-Reason": f"agent_{ag_state}"})
        return Response(status_code=204)
    task = db.get(Task, run.task_id)
    assert task is not None, "claimed run has no task"
    if project and not task.project:
        task.project = project
    if workspace and not task.workspace:
        task.workspace = workspace
    if files and not task.files:
        task.files = [f.strip() for f in files.split(",") if f.strip()]
    emit_event(db, type="task_claimed", entity="task", entity_id=task.id,
                       run_id=run.id, payload={"agent": agent, "attempt": task.attempt})
    db.add(task)
    db.commit()
    db.refresh(run)
    from mio_taskhub.read_evidence import build_claim_context
    resp = {"id": run.id, "task_id": run.task_id, "state": run.state.value,
            "agent_name": run.agent_name, "attempt": run.attempt}
    if plain_token:
        resp["run_token"] = plain_token
    resp.update(build_claim_context(task))
    # TH-01（FR-2/FR-3）：route 在选完候选之后调用，不参与排序；
    # 任何异常都降级为 null，绝不影响领取结果。
    try:
        from mio_taskhub.mio_bridge import record_route_decision
        resp["route"] = record_route_decision(db, task, run)
    except Exception:
        resp["route"] = None
    return resp


@router.post("/{task_id}/confirm")
def confirm_high_risk(task_id: str, body: dict, db: Session = Depends(get_session)):
    """Phase 1：高风险人工确认（自由字符串，Phase 2 再接身份）。"""
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "task not found")
    confirmed_by = str((body or {}).get("confirmed_by") or "").strip()
    if not confirmed_by:
        raise HTTPException(422, "confirmed_by is required")
    latest = db.exec(
        select(Run).where(Run.task_id == task_id).order_by(col(Run.started_at).desc())
    ).first()
    if latest is not None and confirmed_by == (latest.agent_name or "") \
            and os.environ.get("MIO_ALLOW_SELF_CONFIRM") != "1":
        raise HTTPException(409, detail={
            "code": "gate.self_confirmation",
            "message": "confirmer must not be the executor",
        })
    t.human_confirmed_at = _now()
    t.human_confirmed_by = confirmed_by[:64]
    t.human_confirm_note = str((body or {}).get("note") or "").strip()[:500]
    emit_event(db, type="task_human_confirmed", entity="task", entity_id=t.id,
               payload={"confirmed_by": t.human_confirmed_by,
                        "scope": (body or {}).get("scope") or "high_risk"})
    db.add(t)
    db.commit()
    db.refresh(t)
    return {"id": t.id, "human_confirmed_at": t.human_confirmed_at.isoformat(),
            "human_confirmed_by": t.human_confirmed_by,
            "human_confirm_note": t.human_confirm_note}
