#!/usr/bin/env python3
"""MCP server for mio-taskhub.

Exposes the local task hub as MCP tools so any MCP-capable agent
(opencode, claude code, codex, hermes, workbuddy, ...) can register,
claim tasks, send heartbeats and submit results as native tool calls.

Run:    python -m mio_taskhub.mcp_server
Config: MIO_TASKHUB_URL (default http://127.0.0.1:48620/api/v1)
"""

import json
import os
import sys
import time
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from mio_taskhub.observability.dep_metrics import DepMetrics

HUB_URL = os.environ.get("MIO_TASKHUB_URL", "http://127.0.0.1:48620/api/v1")
TIMEOUT = 15.0

_headers = {}
_token = os.environ.get("MIO_TASKHUB_TOKEN", "")
if _token:
    _headers["Authorization"] = f"Bearer {_token}"
_client = httpx.AsyncClient(timeout=TIMEOUT, headers=_headers)

mcp = FastMCP(
    "mio_taskhub_mcp",
    instructions=(
        "mio-taskhub 是一个本地跨 agent 任务中心，通过本服务以工具调用的方式使用。\n"
        "对话使用规范：\n"
        "- **会话开始先调 taskhub_my_inbox**：它会告诉你有哪些事只有用户能决策（依赖阻塞/open 决策/待验收/失败待处置），把入口交给用户，别让决策沉在看板里。\n"
        "- **遇到只有用户能决策的问题，用 taskhub_add_decision 登记**（question + options + recommendation），呈现给用户等裁决；用户明示选择后才能调 taskhub_resolve_decision，把用户原话放进 rationale。不要替用户选。\n"
        "- 用户提到 任务/看板/派活/进度/待办/活干完没/安排 时，优先调用 taskhub_status 获取全局上下文。\n"
        "- 看板渲染：把 taskhub_status 结果渲染成 markdown 表格（阶段|数量|任务列表），不要贴原始 JSON。\n"
        "- 只读询问（看进度/看板）时只调 taskhub_status / taskhub_get_task / taskhub_list_tasks，不创建不修改。\n"
        "- 建任务用 taskhub_create_task，写清描述/验收标准；先给用户复述标题+描述，确认后再提交。\n"
        "- **拆分时先定用哪套结构，两套数据互不相通**：① 单个任务内部的勾选步骤 → taskhub_add_subtask（写入 Subtask 表，任务详情「清单」tab，不能独立 claim、无状态机、不参与依赖分层）；② 需要多个可独立 claim、有先后依赖、要算关键路径的平级任务 → 用 taskhub_create_task 逐个建任务，每个的 labels 里带 `part-of:<owner>`（owner 取根任务 id），并用 depends_on 连依赖，任务详情「工作流」tab 与 taskhub_get_workstream 才会看到这一组。判断依据是「这一步要不要单独派活、要不要单独出结果」：要 → ②，不要 → ①。\n"
        "- taskhub_decompose_apply 创建的是带 parent_id 的平级 Task，**不会自动加 `part-of` 标签**，因此拆出来的任务不会出现在工作流面板；需要工作流视图时，建单阶段就得自己带上标签，或事后由人补 labels。\n"
        "- 推进阶段用 taskhub_advance_stage，需带产出物路径/审查结论，缺失时先向用户要。\n"
        "- 任务完成后用 taskhub_submit_result 提交，并向用户一句话汇报结果（成功/失败+原因）。\n"
        "执行类流程：taskhub_register 注册 → taskhub_claim 领取 → taskhub_heartbeat 心跳 → taskhub_submit_result 提交结果。\n"
        "- **taskhub_heartbeat 与 taskhub_submit_result 必须传 agent（与 claim 时同一个 agent 名）**：服务端校验 run 所有权，传错返 403；run 已结束再提交返 409。\n"
        "- **claim 返回的 run_token 要保存并在后续 heartbeat / submit_result 里带上**：这是本 run 的唯一凭据（服务端只存 sha256，丢了无法找回）。带错 403；启用 MIO_TASKHUB_RUN_TOKEN_REQUIRED=1 的部署不带也 403。\n"
        "- 空闲时周期性调用 taskhub_agent_heartbeat 保持在线，否则超时会被标记离线；未注册时调用会自动注册。"
        "文档强制 consult（开发前必读，Read Evidence 门控）：\n"
        "- taskhub_claim 会返回 branch / required_reads / required_fr / documents（内联预览，**不等于已读**）。\n"
        "- 动手写码前，必须对 required_reads 里的每个 kind 调用 taskhub_read_document(task_id, kind, run_id=<claim 返回的 run id>)，产生 ReadEvidence。\n"
        "- 写代码/测试时引用 requirement 里的 FR-n 编号（可追溯，详见仓库 doc-consult-enforcement-plan.md）。\n"
        "- 代码分支命名为 task-<id>（id 为 8 位十六进制）；本地 pre-push 钩子校验 spec/api/plan 已 approved 且引用的 FR-n 真实存在。\n"
        "- taskhub_submit_result 成功路径会校验 ReadEvidence：required reads 缺失或文档版本已变更 → 422（服务端强制，绕不过）；可用 taskhub_read_status 查看还差哪些。\n"
        "- spec/api/plan 未批准时**不要自行推进文档状态**：taskhub_set_doc_status 需管理面凭据（F-004），执行 agent 调用会被 403；等人工/前端批准后再编码，需要时向用户说明阻塞点。\n"
        "- **destructive 操作由人执行，agent 不要自助**（F-004 第 3 步，服务端强制）：取消任务（taskhub_cancel_task）、删清单项（taskhub_delete_subtask）、推进文档状态（taskhub_set_doc_status）、强制生成灵感（taskhub_force_generate）都要求管理面凭据——MCP 客户端默认拦截，即使 MIO_MCP_ALLOW_DESTRUCTIVE=1 放行了客户端层，服务端仍会 403（该开关只影响 MCP 客户端，服务端不认）。需要这些动作时向用户说明，由人/前端完成。\n"
        "同项目参考（软信息，只给参考不强制）：\n"
        "- claim 返回的 lessons 字段来自**同workspace 近期已完成任务**，含 test_hints（这个项目测试怎么跑）/ file_layout（文件通常放哪）/ pitfalls（已知坑）。\n"
        "- **动手前先看 lessons**：照着 test_hints 的方式写测试，比事后被检查更有效。\n"
        "- lessons 是空数组很常见（该项目暂无已完成任务），不是错误；source_count 为 0 即表示无历史可参考。"
    ),
)


def _audit_risk_block(method: str, path: str, reason: str):
    """记录被门控拒绝的高风险调用（可查）。best-effort，不影响主流程。

    注意：此处**不走 emit_event**（其 after_commit 广播会在运行中的事件循环里
    调 asyncio.run 抛 'Event loop is closed'）——直接写 event 行，避免触发广播钩子。
    """
    try:
        import logging
        logging.getLogger("mio_taskhub.mcp").warning(
            "MCP risk gate blocked: %s %s — %s", method, path, reason)
    except Exception:
        pass
    try:
        import json as _json

        from sqlmodel import Session

        from mio_taskhub.db import engine
        from mio_taskhub.models import Event
        with Session(engine) as db:
            db.add(Event(type="mcp_risk_blocked", entity="mcp",
                         entity_id=f"{method} {path}",
                         payload=_json.dumps({"method": method, "path": path, "reason": reason},
                                             ensure_ascii=False)))
            db.commit()
    except Exception:
        pass


async def _request(method: str, path: str, params: dict | None = None, body: dict | None = None,
                   headers: dict | None = None) -> dict:
    """调用 hub HTTP API，统一处理错误。"""
    # 统一风险门控（task 7d7ff97a）：所有工具经此处收口，destructive 默认拒绝。
    from mio_taskhub import mcp_risk
    allowed, reason = mcp_risk.check(method, path)
    if not allowed:
        _audit_risk_block(method, path, reason)
        return {"error": reason, "risk": mcp_risk.classify(method, path), "blocked": True}
    start = time.perf_counter()
    try:
        resp = await _client.request(method, f"{HUB_URL}{path}", params=params, json=body,
                                     headers=headers or None)
        elapsed_ms = (time.perf_counter() - start) * 1000
        op = f"{method} {path}"
        DepMetrics.record("mcp", op, elapsed_ms, success=(resp.status_code < 400))
        if resp.status_code == 204:
            return {}
        resp.raise_for_status()
        return resp.json()
    except httpx.ConnectError:
        elapsed_ms = (time.perf_counter() - start) * 1000
        DepMetrics.record("mcp", f"{method} {path}", elapsed_ms, success=False)
        return {"error": f"无法连接 mio-taskhub 服务（{HUB_URL}）。请先启动：python -m uvicorn mio_taskhub.main:app --port 48620"}
    except httpx.HTTPStatusError as e:
        elapsed_ms = (time.perf_counter() - start) * 1000
        DepMetrics.record("mcp", f"{method} {path}", elapsed_ms, success=False)
        # 409/422 的 detail 里带 code / message / hint（例如 claim.agent_not_online）。
        # 只回 "HTTP 409: {json}" 等于让调用方自己去解析，这里抬成首层字段。
        body = None
        try:
            body = e.response.json()
        except Exception:
            body = None
        detail = body.get("detail") if isinstance(body, dict) else None
        msg = None
        if isinstance(detail, dict):
            msg = detail.get("message") or detail.get("code")
        elif isinstance(detail, str):
            msg = detail
        out = {"error": f"HTTP {e.response.status_code}: {msg or e.response.text[:200]}"}
        if isinstance(detail, dict):
            for k in ("code", "hint", "state", "agent", "agent_status", "last_heartbeat", "missing"):
                if detail.get(k) is not None:
                    out[k] = detail[k]
        return out
    except httpx.HTTPError as e:
        elapsed_ms = (time.perf_counter() - start) * 1000
        DepMetrics.record("mcp", f"{method} {path}", elapsed_ms, success=False)
        return {"error": f"请求失败: {e}"}


def _fmt(data: dict, pretty: bool = True) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2 if pretty else None)


def _tool(
    name: str,
    title: str,
    method: str,
    path: str,
    read_only: bool,
    destructive: bool,
    desc: str,
    idempotent: bool | None = None,
):
    """返回带有保守、显式副作用语义的 MCP 工具装饰器。

    只读工具默认幂等；写工具默认非幂等。写工具只有在端点行为经过验证、
    相同参数重复调用不会产生额外副作用时，才允许显式传 idempotent=True。
    不根据 HTTP 方法推断：例如 POST /agents/register 会重复写审计事件，
    POST /agents/heartbeat 会刷新时间戳，都不能声明为严格幂等。
    """
    idempotent_hint = read_only if idempotent is None else idempotent
    annotations = {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent_hint,
        "openWorldHint": False,
    }
    def decorator(func):
        return mcp.tool(name=name, title=title, description=desc, annotations=annotations)(func)
    return decorator


@_tool(name="taskhub_status", title="查看任务中心全局状态", method="GET", path="/board/summary", read_only=True, destructive=False, desc="一次获取全局上下文：各阶段任务计数、待领取队列、执行中任务、心跳超时/超期告警、最近完成与下一步建议。")
async def taskhub_status(
    agent: str = Field(default="", description="当前 agent 名称（可选），传入后 running 只列该 agent 的任务", max_length=64),
) -> str:
    params = {"agent": agent} if agent else None
    return _fmt(await _request("GET", "/board/summary", params=params))


@_tool(name="taskhub_my_inbox", title="待我处理决策收件箱", method="GET", path="/tasks/inbox", read_only=True, destructive=False, desc="**会话开始先调这个**：三个只有用户能解的决策队列——待决策（依赖阻塞 + open 决策，最老的在前）/ 待你验收（Run 完成等采纳，最老的在前）/ 失败待处置（重试/放弃，最新的在前）。机器噪声恒过滤（idea-reviewer/insight/变更/溯因/自测）。每条带 action 提示（要做什么、调哪个接口）。把结果渲染成三段 markdown 列表交给用户决策，不要自己替用户批量处置。")
async def taskhub_my_inbox() -> str:
    return _fmt(await _request("GET", "/tasks/inbox"))


@_tool(name="taskhub_add_decision", title="登记一条待用户裁决的决策", method="POST", path="/decisions", read_only=False, destructive=False, desc="把一个「需要用户决策的问题」登记为一等公民 Decision 实体：question 必填；options 建议传 [{label, note}]（方案+理由）；可带 recommendation（agent 倾向）、task_id（关联任务）、deadline、source（登记来源，如 'agent:opencode'）。登记后会出现在 taskhub_my_inbox 的 decide 队列和 Web 决策面板，等用户裁决。⚠️ 你只负责登记和给建议，不要自己替用户选。")
async def taskhub_add_decision(
    question: str = Field(description="需要用户决策的问题（一句话，如：大屏骨架依赖已取消，G1 是换前置还是整条放弃？）", min_length=1, max_length=512),
    options: str = Field(default="", description='选项数组 JSON 字符串，如 [{"label":"换前置","note":"保住大屏线"}]；不需要选项就传空串', max_length=4096),
    recommendation: str = Field(default="", description="agent 的倾向性建议（只是建议，最终用户裁决）", max_length=512),
    task_id: str = Field(default="", description="关联任务 id（8 位十六进制，可选）", max_length=32),
    context: str = Field(default="", description="背景说明（可选）", max_length=2048),
    deadline: str = Field(default="", description="截止时间 ISO 8601（可选，如 2026-11-14T12:00）", max_length=32),
    source: str = Field(default="", description="登记来源标识（如 agent:codex）", max_length=64),
) -> str:
    import json as _json
    body: dict = {"question": question}
    if options.strip():
        try:
            body["options"] = _json.loads(options)
        except _json.JSONDecodeError as e:
            return _fmt({"error": 'options 不是合法 JSON：%s。你要做的是：传 JSON 数组字符串，'
                                  '如「[{"label":"方案A"}]」，或留空' % e})
    for k, v in (("recommendation", recommendation), ("task_id", task_id),
                 ("context", context), ("deadline", deadline), ("source", source)):
        if str(v).strip():
            body[k] = v
    return _fmt(await _request("POST", "/decisions", body=body))


@_tool(name="taskhub_resolve_decision", title="裁决一条决策（须用户已明示选择）", method="POST", path="/decisions/{id}/resolve", read_only=False, destructive=False, desc="对一条 open 决策落裁决：decision_id 必填；choice 必填（用户选的方案，来自 options.label 或用户自由作答）；rationale 记录用户给的理由。⚠️ 只有当用户在对话里明确做出选择后才能调用——把用户原话放 rationale，不要自己编。裁决后决策从 decide 队列消失，choice/rationale 永久留档（审计只增不改）。终态再裁决返 409。")
async def taskhub_resolve_decision(
    decision_id: str = Field(description="决策 id（从 taskhub_my_inbox decide 队列或 GET /decisions 拿）", min_length=1, max_length=64),
    choice: str = Field(description="用户选择的结论（如 options 里的 label，或用户原话）", min_length=1, max_length=512),
    rationale: str = Field(default="", description="用户给出的理由/原话（留档审计）", max_length=2048),
    decider: str = Field(default="user", description="裁决人标识（默认 user）", max_length=64),
) -> str:
    return _fmt(await _request("POST", f"/decisions/{decision_id}/resolve",
                               body={"choice": choice, "rationale": rationale, "decider": decider}))


@_tool(name="taskhub_register", title="注册 Agent 到任务中心", method="POST", path="/agents/register", read_only=False, destructive=False, desc="将当前 agent 注册到 mio-taskhub，使其在 Web 看板显示为在线。重复注册会刷新在线状态，幂等安全。所有 agent 执行任务前应先注册。")
async def taskhub_register(
    name: str = Field(description="Agent 名称，如 opencode / claude-code / codex / hermes", min_length=1, max_length=64),
    agent_type: str = Field(default="cli", description="Agent 类型标签", max_length=32),
) -> str:
    return _fmt(await _request("POST", "/agents/register", body={"name": name, "agent_type": agent_type}))


@_tool(name="taskhub_agent_heartbeat", title="Agent 心跳保活", method="POST", path="/agents/heartbeat", read_only=False, destructive=False, desc="保持 agent 在线（心跳保活）。空闲时周期性调用（建议约 1 分钟一次），避免超过 180s 被标记离线。未注册的 name 会自动注册（upsert）。**心跳停了不会永久失能**：offline 状态下调 taskhub_claim 会自动把 agent 翻回 online 并写 agent_online 事件（reason=claim_revive），除非部署设了 MIO_CLAIM_REVIVE_OFFLINE_AGENT=0。")
async def taskhub_agent_heartbeat(
    name: str = Field(description="当前 agent 名称，需与 register 一致", min_length=1, max_length=64),
) -> str:
    return _fmt(await _request("POST", "/agents/heartbeat", body={"name": name}))


@_tool(name="taskhub_claim", title="领取一个任务", method="POST", path="/tasks/claim", read_only=False, destructive=False, desc="按关联度 + 优先级 + FIFO 领取一个排队任务，或按 task_id 直接认领指定任务，返回 Run id + task 详情，并内联 branch / required_reads / required_fr / documents（预览）+ lessons（同项目参考）。**必须领指定任务时务必传 task_id**：不传将按相关度挑选，可能领到其他任务（trace claim-taskid-mcp-drop-20260927）。**内联预览不等于已读**：动手前必须对 required_reads 逐一调用 taskhub_read_document(task_id, kind, run_id=<本 run>) 产生 ReadEvidence，否则 taskhub_submit_result 会被 422 拦截。**动手前先看 lessons.test_hints**：那是同项目近期已完成任务的测试做法，照着写比事后被检查有效；为空数组表示该项目暂无历史，不是错误。**领不到时会说清原因**：传了 task_id 却领不到 → 409 且带 code（claim.agent_not_online / claim.task_not_queued / claim.not_ready）与 hint；不传 task_id 的轮询式领取 → 空 204，原因在 X-Claim-Reason 响应头；offline 的 agent 默认自动复活而非拒绝。")
async def taskhub_claim(
    agent: str = Field(description="当前 agent 名称，需先注册", min_length=1, max_length=64),
    agent_type: str | None = Field(default=None, description="若设置，只领取匹配该类型的任务；不传则自动回查注册 agent_type", max_length=32),
    task_id: str | None = Field(default=None, description="指定领取某个任务（按 id 直接认领，无视阶段），用于点名提取特定任务", max_length=64),
    project: str | None = Field(default=None, description="关联项目名", max_length=200),
    workspace: str | None = Field(default=None, description="工作区根路径", max_length=500),
    files: str | None = Field(default=None, description="逗号分隔的文件路径列表", max_length=2000),
) -> str:
    # 取证日志：opencode 会把 MCP stderr 收进其 log，点名/相关度挑选争议可据此定责
    sys.stderr.write("[mcp-claim] agent=%s task_id=%r agent_type=%r\n" % (agent, task_id, agent_type))
    sys.stderr.flush()
    query = {"agent": agent}
    if agent_type:
        query["agent_type"] = agent_type
    if task_id:
        query["task_id"] = task_id
    if project:
        query["project"] = project
    if workspace:
        query["workspace"] = workspace
    if files:
        query["files"] = files
    claim = await _request("POST", "/tasks/claim", params=query)
    if "error" in claim:
        return _fmt(claim)
    if not claim.get("id"):
        # 空响应有两种含义：真的没有可领任务，或 agent 被置 offline 导致全被拒。
        # 后者此前只显示「当前没有可领取的任务」，把人引到错误方向。
        diag = await _request("GET", f"/agents/{agent}")
        info = {"message": "本次没有领到任务", "available": False}
        if isinstance(diag, dict) and "error" not in diag:
            info.update({"agent": agent, "agent_status": diag.get("status"),
                         "last_heartbeat": diag.get("last_heartbeat")})
            if not diag.get("can_claim"):
                info["message"] = (
                    f"agent「{agent}」当前状态是 {diag.get('status')}，服务端只允许 online 的 agent 领取任务，"
                    "所以这次没领到——不是没有任务。")
                info["hint"] = diag.get("hint")
                info["available"] = True   # 有任务可领，但 agent 这边被拦
        return _fmt(info)
    detail = await _request("GET", f"/tasks/{claim['task_id']}")
    return _fmt({**claim, "task": detail if "error" not in detail else {}})


@_tool(name="taskhub_heartbeat", title="发送任务心跳", method="POST", path="/runs/{run_id}/heartbeat", read_only=False, destructive=False, desc="更新 run 状态为 running 并上报进度（0-100）。执行任务期间定期调用，避免被判定超时。**agent 必填**：服务端据此校验 run 所有权，传错会被 403 拒绝（run.not_owner）。**run_token 建议传**（claim 响应返回的 run_token）：服务端比对 per-run 凭据，带错 403（run.token_mismatch）；启用 MIO_TASKHUB_RUN_TOKEN_REQUIRED=1 的部署不带会被 403（run.token_required）。")
async def taskhub_heartbeat(
    run_id: str = Field(description="Run 唯一标识（claim 返回的 id）", min_length=1),
    agent: str = Field(description="本次执行的 agent 名称（claim 时用的那个），用于所有权校验", min_length=1),
    progress: int = Field(default=50, description="进度百分比 0-100", ge=0, le=100),
    checkpoint: str | None = Field(default=None, description="阶段检查点描述", max_length=500),
    run_token: str | None = Field(default=None, description="per-run 凭据（claim 响应返回的 run_token），经 X-Run-Token 头携带"),
) -> str:
    body: dict[str, Any] = {"progress": progress, "pid": os.getpid()}
    if checkpoint is not None:
        body["checkpoint"] = checkpoint
    extra = {"X-Run-Token": run_token} if run_token else None
    resp = await _request("POST", f"/runs/{run_id}/heartbeat",
                          params={"agent": agent}, body=body, headers=extra)
    # T0.7 生命周期埋点：agent 侧本地已发计数（fire-and-forget，全吞）。
    # delivered=false + Hub 无 heartbeat 行 = 网络/Hub 侧丢的对账证据。
    try:
        from mio_taskhub.observability.lifecycle import note_heartbeat_sent
        note_heartbeat_sent(run_id,
                            delivered=not (isinstance(resp, dict) and "error" in resp))
    except Exception:
        pass
    return _fmt(resp)


@_tool(name="taskhub_submit_result", title="提交任务执行结果", method="POST", path="/runs/{run_id}/result", read_only=False, destructive=False, desc="提交 run 的最终结果（成功/失败）。成功后任务标记 completed；失败时若未超最大重试次数会进入 retrying 并重新排队，否则标记 failed。**agent 必填**：服务端据此校验 run 所有权与状态可提交性，传错会被 403 拒绝（run.not_owner）、run 已结束会被 409 拒绝（run.not_submittable）。**run_token 建议传**（claim 响应返回的 run_token，经 X-Run-Token 头携带）：per-run 凭据校验，带错 403；强制部署（MIO_TASKHUB_RUN_TOKEN_REQUIRED=1）不带会被 403。**成功提交有 Read Evidence 前置门控**：本次 run 若未读过 required 文档（或文档在读取后被改动）会返回 422，先 taskhub_read_document(run_id=...) 补齐或用 taskhub_read_status 自查。失败提交不受该门控限制。")
async def taskhub_submit_result(
    run_id: str = Field(description="Run 唯一标识（claim 返回的 id）", min_length=1),
    agent: str = Field(description="本次执行的 agent 名称（claim 时用的那个），用于所有权校验", min_length=1),
    success: bool = Field(default=True, description="是否成功"),
    result: str = Field(default="", description="结果描述 / 产出摘要", max_length=4000),
    exit_code: int | None = Field(default=None, description="退出码（默认 0 成功 / 1 失败）"),
    evidence: dict | None = Field(default=None, description="完成证据：verification.commands/tests/artifacts"),
    run_token: str | None = Field(default=None, description="per-run 凭据（claim 响应返回的 run_token），经 X-Run-Token 头携带"),
) -> str:
    body: dict[str, Any] = {"success": success, "result": result}
    if exit_code is not None:
        body["exit_code"] = exit_code
    if evidence is not None:
        body["evidence"] = evidence
    extra = {"X-Run-Token": run_token} if run_token else None
    return _fmt(await _request("POST", f"/runs/{run_id}/result",
                               params={"agent": agent}, body=body, headers=extra))


@_tool(name="taskhub_list_tasks", title="列出任务", method="GET", path="/tasks", read_only=True, destructive=False, desc="列出任务看板，可按状态 / 目标 agent 类型过滤。用于了解待办、进行中和历史任务。")
async def taskhub_list_tasks(
    state: str | None = Field(default=None, description="按状态过滤：queued/claimed/running/retrying/completed/failed"),
    agent_type: str | None = Field(default=None, description="只显示匹配该 agent 类型的任务"),
) -> str:
    query = {}
    if state:
        query["state"] = state
    if agent_type:
        query["agent_type"] = agent_type
    data = await _request("GET", "/tasks", params=query)
    if isinstance(data, list):
        return _fmt({"count": len(data), "tasks": data})
    return _fmt(data)


@_tool(name="taskhub_get_task", title="查看任务详情", method="GET", path="/tasks/{task_id}", read_only=True, destructive=False, desc="查看单个任务的完整详情（标题、描述、优先级、依赖、重试次数等）。")
async def taskhub_get_task(
    task_id: str = Field(description="任务唯一标识", min_length=1),
) -> str:
    return _fmt(await _request("GET", f"/tasks/{task_id}"))


@_tool(name="taskhub_get_workstream", title="查看工作流分组", method="GET", path="/tasks/{task_id}/workstream", read_only=True, destructive=False, desc="查看任务所属的工作流分组（只读）：服务端按 labels 里的 part-of:<owner> 聚合平级成员，成员任务会向上解析 owner。返回 nodes/edges/layers（依赖分层）/blocked/external（组外前置）/missing（缺失依赖）/cycle（依赖环）/stats（total、done、blocked、estimate_min、critical_path）。成员是各自独立的 Task，可单独 claim。**这不是任务详情的「清单」tab**：清单是 Subtask 勾选表，不在此接口返回。若需要新建一组工作流成员，用 taskhub_create_task 带 labels 的 part-of:<owner> 与 depends_on。")
async def taskhub_get_workstream(
    task_id: str = Field(description="任务唯一标识；传成员任务 id 时会自动解析到所属 owner", min_length=1),
) -> str:
    return _fmt(await _request("GET", f"/tasks/{task_id}/workstream"))


def _doc_path_from(task: dict, kind: str) -> str:
    """解析 kind -> 路径：优先 doc_paths，回退旧的 spec_path/plan_path 列。"""
    paths = task.get("doc_paths") or {}
    if isinstance(paths, dict):
        v = str(paths.get(kind) or "").strip()
        if v:
            return v
    return str(task.get(f"{kind}_path") or "").strip()


@_tool(name="taskhub_read_spec", title="读取任务 spec 设计文档", method="GET", path="/tasks/{task_id}/spec", read_only=True, destructive=False, desc="读取任务的 spec（设计文档）内容。任务进入 design 阶段需提供 spec_path。")
async def taskhub_read_spec(
    task_id: str = Field(description="任务唯一标识", min_length=1),
) -> str:
    task = await _request("GET", f"/tasks/{task_id}")
    if "error" in task:
        return _fmt(task)
    spec_path = _doc_path_from(task, "spec")
    if not spec_path:
        return (f"任务 {task_id} 未设置 spec 文档路径（尚未进入 design 阶段或未填写设计文档）。"
                "可用 taskhub_advance_stage 推进到 design 时提供 spec_path，"
                "或用 taskhub_update_task 的 doc_paths 参数指定。")
    return _read_doc(task, spec_path, "spec")


@_tool(name="taskhub_read_plan", title="读取任务 plan 实现计划", method="GET", path="/tasks/{task_id}/plan", read_only=True, destructive=False, desc="读取任务的 plan（实现计划）内容。任务进入 planning 阶段需提供 plan_path。")
async def taskhub_read_plan(
    task_id: str = Field(description="任务唯一标识", min_length=1),
) -> str:
    task = await _request("GET", f"/tasks/{task_id}")
    if "error" in task:
        return _fmt(task)
    plan_path = _doc_path_from(task, "plan")
    if not plan_path:
        return (f"任务 {task_id} 未设置 plan 文档路径（尚未进入 planning 阶段或未填写计划文档）。"
                "可用 taskhub_advance_stage 推进到 planning 时提供 plan_path，"
                "或用 taskhub_update_task 的 doc_paths 参数指定。")
    return _read_doc(task, plan_path, "plan")


def _read_doc(task: dict, path_str: str, kind: str) -> str:
    """按 spec/plan 路径读取文档内容，处理相对路径与缺失情况。"""
    import pathlib
    p = pathlib.Path(path_str)
    if not p.is_absolute():
        base = (task.get("workspace") or "").strip()
        if not base:
            return (f"任务未设置 workspace，且 {kind}_path 为相对路径「{path_str}」，无法确定基准目录。"
                    f"请改用绝对路径，或在任务中填写 workspace 后重试。")
        p = pathlib.Path(base) / p
    p = p.resolve()
    # 2026-11-07 安全修复（P0-2）：与 REST GET /doc 同一套边界，MCP 不再绕过。
    from mio_taskhub import path_guard
    scope_err = path_guard.doc_read_error(task.get("workspace") or "", p)
    if scope_err:
        return f"读取被拒绝（{kind}）：{scope_err}"
    if not p.exists():
        return (f"任务 {task.get('id', '?')} 的 {kind} 文件不存在：{p}\n"
                f"（基于 workspace「{base}」解析）")
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return f"读取 {kind} 文件失败：{p}\n{e}"
    MAX = 200_000
    if len(text) > MAX:
        text = text[:MAX] + f"\n\n...[已截断，超出 {MAX} 字符]"
    return f"# {kind}: {p}\n\n{text}"


@_tool(name="taskhub_list_documents", title="列出任务文档", method="GET", path="/tasks/{task_id}/documents", read_only=True, destructive=False, desc="列出任务的全部文档：字段关联（doc_paths）与工作区自动发现（.md 扫描）两部分，含 kind / 相对路径 / 大小 / 来源。")
async def taskhub_list_documents(
    task_id: str = Field(description="任务唯一标识", min_length=1),
) -> str:
    return _fmt(await _request("GET", f"/tasks/{task_id}/documents"))


@_tool(name="taskhub_read_document", title="按类型读取任务文档", method="GET", path="/tasks/{task_id}/doc", read_only=False, destructive=False, desc="按 kind 读取任务文档正文（全部类型：spec/plan/review/requirement/test/architecture/api/readme/changelog）。**传 run_id（来自 taskhub_claim）会记录 ReadEvidence**——submit_result 成功路径要求 required_reads 全部有 evidence，缺失/版本变更会 422。因此领任务后写码前，务必带 run_id 读取 required_reads 中的 spec/api/requirement。")
async def taskhub_read_document(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    kind: str = Field(description="文档类型：spec/plan/review/requirement/test/architecture/api/readme/changelog"),
    run_id: str | None = Field(default=None, description="本次执行的 run id（taskhub_claim 返回）。传入即记录 ReadEvidence，供 submit 门控校验。"),
    agent: str | None = Field(default=None, description="当前 agent 名称（可选，随 evidence 留存）", max_length=64),
) -> str:
    params = {"kind": kind}
    if run_id:
        params["run_id"] = run_id
    if agent:
        params["agent"] = agent
    return _fmt(await _request("GET", f"/tasks/{task_id}/doc", params=params))


@_tool(name="taskhub_read_status", title="查看本次执行的阅读证据状态", method="GET", path="/runs/{run_id}/read-evidence", read_only=True, destructive=False, desc="查看本次 run 是否已满足 submit 的必读要求：required_reads（必读项）、read_ok（已读且版本一致）、missing（没读）、stale（文档已被改动需重读）、passed。提交前用它自查。")
async def taskhub_read_status(
    run_id: str = Field(description="Run 唯一标识（claim 返回的 id）", min_length=1),
) -> str:
    return _fmt(await _request("GET", f"/runs/{run_id}/read-evidence"))


@_tool(name="taskhub_ratchet_status", title="查看任务棘轮基线", method="GET", path="/tasks/{task_id}/ratchet", read_only=True, destructive=False, desc="查看任务级棘轮基线：各文档 kind 的质量分 / 用例数**历史最好值**。棘轮门控要求后续不得低于基线（回退即 422）；确为有意下调时用 force=true 留痕。")
async def taskhub_ratchet_status(
    task_id: str = Field(description="任务唯一标识", min_length=1),
) -> str:
    return _fmt(await _request("GET", f"/tasks/{task_id}/ratchet"))


@_tool(name="taskhub_write_document", title="写入任务文档", method="PUT", path="/tasks/{task_id}/doc", read_only=False, destructive=False, desc="写入/追加任务文档正文并自动登记到 doc_paths，让 agent 可直接产出设计/计划/审查等文档，无需先手工放文件。缺省写到 workspace 下 docs/<kind>.md。")
async def taskhub_write_document(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    kind: str = Field(description="文档类型：spec/plan/review/requirement/test/architecture/api/readme/changelog"),
    content: str = Field(description="文档正文（Markdown）"),
    path: str | None = Field(default=None, description="相对 workspace 的路径；缺省沿用该类型已登记路径，再缺省为 docs/<kind>.md"),
    mode: str | None = Field(default=None, description="overwrite（默认，整篇替换）或 append（追加到末尾，适合 changelog/审查记录）"),
    overwrite: bool | None = Field(default=None, description="仅 overwrite 模式生效：传 false 且文件已存在时返回 409，避免误覆盖"),
) -> str:
    body: dict[str, Any] = {"content": content}
    if path is not None:
        body["path"] = path
    if mode is not None:
        body["mode"] = mode
    if overwrite is not None:
        body["overwrite"] = overwrite
    return _fmt(await _request("PUT", f"/tasks/{task_id}/doc", params={"kind": kind}, body=body))


@_tool(name="taskhub_scaffold_docs", title="生成文档链骨架", method="POST", path="/tasks/{task_id}/docs/scaffold", read_only=False, destructive=False, desc="按「软件项目文档链」一次性生成 7 份文档骨架：需求规格→架构设计→模块 Spec→状态模型→接口契约→测试验收→部署运维，含章节骨架与上下游追溯链接。已有文件不覆盖（overwrite=true 才重置模板）。适合在任务起步时为 agent 准备完整的开发文档框架。")
async def taskhub_scaffold_docs(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    kinds: list[str] | None = Field(default=None, description="只生成链内子集，缺省全部 7 份（requirement/architecture/spec/data-model/api/test/runbook）"),
    overwrite: bool | None = Field(default=None, description="默认 false：已存在的文件跳过不覆盖；true 时重置为模板（慎用）"),
) -> str:
    body: dict[str, Any] = {}
    if kinds is not None:
        body["kinds"] = kinds
    if overwrite is not None:
        body["overwrite"] = overwrite
    return _fmt(await _request("POST", f"/tasks/{task_id}/docs/scaffold", body=body))


@_tool(name="taskhub_set_doc_status", title="推进文档生命周期", method="POST", path="/tasks/{task_id}/doc/{kind}/status", read_only=False, destructive=True, desc="推进文档生命周期状态机（严格向前不允许回退）：requirement/PRD draft→approved；spec draft→review→approved；decision/ADR proposed→accepted→superseded；plan draft→approved→done；test planned→passed/failed；milestone/Release planned→released；incident open→resolved→closed。文档首次写入时自动落初始状态。**该动作属验收，需管理面凭据（F-004）：MCP 客户端默认拦截；即使客户端放行，服务端 destructive 门控仍要求管理面凭据，执行 agent 收到的是明确 HTTP 403（admin.token_required / admin.local_confirmation_required）——由人/前端（DocPanel + 管理面凭据）完成。**")
async def taskhub_set_doc_status(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    kind: str = Field(description="文档类型（需有生命周期的 kind）：requirement/spec/decision/plan/test/milestone/incident"),
    state: str = Field(description="目标状态，如 approved / review / accepted / superseded / done / passed / failed / released / resolved / closed"),
    note: str | None = Field(default=None, description="备注，如 ADR superseded 时的替代决策编号"),
) -> str:
    body: dict[str, Any] = {"state": state}
    if note is not None:
        body["note"] = note
    return _fmt(await _request("POST", f"/tasks/{task_id}/doc/{kind}/status", body=body))


@_tool(name="taskhub_doc_quality", title="文档质量报告", method="GET", path="/tasks/{task_id}/doc/quality", read_only=True, destructive=False, desc="全链文档质量报告：各文档质量分（必需章节/模板注释残留/必需表格数据行/链接有效性）+ FR↔测试用例追溯缺口。写阶段即可发现空心文档；推进 review/approved/done 时质量门会拦截带阻断问题的文档（force 可绕过留痕）。")
async def taskhub_doc_quality(
    task_id: str = Field(description="任务唯一标识", min_length=1),
) -> str:
    return _fmt(await _request("GET", f"/tasks/{task_id}/doc/quality"))


@_tool(name="taskhub_doc_revision", title="文档修订指令", method="GET", path="/tasks/{task_id}/doc/{kind}/revision", read_only=True, destructive=False, desc="把文档质量结果反哺成可执行的修订指令（问题清单带修法 + 保留范围 + 完成标准），写的人照做重写即可。质量闭环：写→查质量→拿修订指令→重写→直到 errors 为空。无问题时 revision_prompt=null。")
async def taskhub_doc_revision(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    kind: str = Field(description="文档类型（需有质量规格）：requirement/architecture/spec/data-model/api/test/runbook"),
) -> str:
    return _fmt(await _request("GET", f"/tasks/{task_id}/doc/{kind}/revision"))


@_tool(name="taskhub_create_task", title="创建任务", method="POST", path="/tasks", read_only=False, destructive=False, desc="向任务中心提交一个新任务，供各 agent 领取执行。")
async def taskhub_create_task(
    title: str = Field(description="任务标题", min_length=1, max_length=200),
    description: str = Field(default="", description="任务详细描述", max_length=4000),
    target_agent_type: str | None = Field(default=None, description="指定可执行的 agent 类型，为空表示任意"),
    fallback_after: int | None = Field(default=None, description="从 created_at 起算的秒数，超过后允许非目标 agent 领取"),
    priority: int = Field(default=0, description="优先级 0-3，越大越优先", ge=0, le=3),
    est_duration_min: int = Field(default=30, description="预估耗时（分钟）", ge=1, le=1440),
    depends_on: list | None = Field(default=None, description="前置任务 id 列表（依赖全部完成后才放行），如 [\"task1\", \"task2\"]。工作流组内用 depends_on 连边，GET /tasks/{id}/workstream 据此算依赖分层、阻塞与关键路径"),
    max_retries: int = Field(default=3, description="最大重试次数", ge=0, le=10),
    acceptance_criteria: str = Field(default="", description="验收标准 / 完成定义"),
    due_at: str | None = Field(default=None, description="截止时间 ISO 格式"),
    labels: list | None = Field(default=None, description="自定义状态标签列表。要归入工作流组，加 part-of:<owner>，owner 为该组根任务 id；带此标签的成员在看板隐藏，只在任务详情「工作流」tab 展示"),
    project: str = Field(default="", description="关联项目名"),
    workspace: str = Field(default="", description="工作区根路径"),
    files: list | None = Field(default=None, description="文件路径列表（相对工作区）"),
    deliverables: list | None = Field(default=None, description="预期产出物路径列表"),
    stage: str = Field(default="brainstorming", description="研发阶段（brainstorming/design/planning/ready/implementing/review/done），ready 才可被领取"),
    doc_paths: dict | None = Field(default=None, description="文档路径映射（kind -> 路径）。kind 取 spec/plan/requirement/test/architecture/api/readme/changelog"),
    spec_path: str | None = Field(default=None, description="设计文档路径（等价于 doc_paths['spec']）"),
    plan_path: str | None = Field(default=None, description="实现计划路径（等价于 doc_paths['plan']）"),
    complexity: str | None = Field(default=None, description="复杂度声明 S/M/L；仅作提示，不自动拆分"),
) -> str:
    body: dict[str, Any] = {k: v for k, v in {
        "title": title, "description": description, "target_agent_type": target_agent_type,
        "fallback_after": fallback_after, "priority": priority, "est_duration_min": est_duration_min,
        "depends_on": depends_on, "max_retries": max_retries, "acceptance_criteria": acceptance_criteria,
        "due_at": due_at, "labels": labels, "project": project, "workspace": workspace,
        "files": files, "deliverables": deliverables, "stage": stage,
        "doc_paths": doc_paths, "spec_path": spec_path, "plan_path": plan_path,
        "complexity": complexity,
    }.items() if v is not None}
    return _fmt(await _request("POST", "/tasks", body=body))


@_tool(name="taskhub_decompose_preview", title="拆分预览与校验", method="POST", path="/tasks/{task_id}/decompose/preview", read_only=True, destructive=False, desc="对顶层任务执行拆分校验（只读）：覆盖 plan item、DAG、验收、契约、边界、复杂度与文档要求。返回 errors/warnings/apply_token；不创建任何任务。")
async def taskhub_decompose_preview(
    task_id: str = Field(description="父任务唯一标识", min_length=1),
    payload: dict = Field(description="拆分请求体：parent_summary/plan_items/children/contracts 等"),
) -> str:
    return _fmt(await _request("POST", f"/tasks/{task_id}/decompose/preview",
                               body=payload))


@_tool(name="taskhub_decompose_apply", title="应用拆分", method="POST", path="/tasks/{task_id}/decompose/apply", read_only=False, destructive=False, desc="复校验后原子创建平级子任务（独立 Task，带 parent_id 与 role=child，不是 Subtask 清单项）并回写父任务 decomposition。**不会自动加 part-of 标签**，因此拆出来的任务不会出现在工作流面板；需要工作流视图就在建单时自己带 labels。请求体与 preview 相同，可带 apply_token。")
async def taskhub_decompose_apply(
    task_id: str = Field(description="父任务唯一标识", min_length=1),
    payload: dict = Field(description="拆分请求体；建议带 preview 返回的 apply_token"),
) -> str:
    return _fmt(await _request("POST", f"/tasks/{task_id}/decompose/apply",
                               body=payload))


@_tool(name="taskhub_update_task", title="更新任务细节", method="PATCH", path="/tasks/{task_id}", read_only=False, destructive=False, desc="更新任务细节字段。仅传需要修改的字段：title/description/acceptance_criteria/due_at/labels/project/fallback_after/doc_paths/spec_path/plan_path。**执行边界字段 workspace/files/deliverables/depends_on/target_agent_type 不在本工具签名里**（F-004 第 3 步收敛）：它们属管理面字段，由人/前端通过 REST PATCH + 管理面凭据修改；agent 建单时的初始边界用 taskhub_create_task（POST 不受字段级管理面校验，路径合法性由服务端 path_guard 兜底）。")
async def taskhub_update_task(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    title: str | None = Field(default=None, description="标题"),
    description: str | None = Field(default=None, description="描述"),
    acceptance_criteria: str | None = Field(default=None, description="验收标准"),
    due_at: str | None = Field(default=None, description="截止时间 ISO 格式"),
    labels: list | None = Field(default=None, description="自定义状态标签列表"),
    project: str | None = Field(default=None, description="项目名"),
    fallback_after: int | None = Field(default=None, description="从 created_at 起算的秒数，超过后允许非目标 agent 领取"),
    doc_paths: dict | None = Field(default=None, description="文档路径映射（kind -> 路径），与现有映射合并；传空字符串可清除该类型。kind 取 spec/plan/requirement/test/architecture/api/readme/changelog"),
    spec_path: str | None = Field(default=None, description="设计文档路径（等价于 doc_paths['spec']，传空字符串清除）"),
    plan_path: str | None = Field(default=None, description="实现计划路径（等价于 doc_paths['plan']，传空字符串清除）"),
) -> str:
    body: dict[str, Any] = {k: v for k, v in {
        "title": title, "description": description, "acceptance_criteria": acceptance_criteria,
        "due_at": due_at, "labels": labels, "project": project,
        "fallback_after": fallback_after,
        "doc_paths": doc_paths, "spec_path": spec_path, "plan_path": plan_path,
    }.items() if v is not None}
    return _fmt(await _request("PATCH", f"/tasks/{task_id}", body=body))


@_tool(name="taskhub_add_subtask", title="添加清单项", method="POST", path="/tasks/{task_id}/subtasks", read_only=False, destructive=False, desc="为任务添加一个清单项（Subtask 勾选步骤，显示在任务详情「清单」tab）。清单项不是独立 Task，不能单独 claim、没有 state/stage、不参与依赖分层。若要拆成多个可独立派发、带依赖的平级任务，改用 taskhub_create_task 并在 labels 里带 part-of:<owner>、用 depends_on 连边，再用 taskhub_get_workstream 查看。")
async def taskhub_add_subtask(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    title: str = Field(description="清单项标题", min_length=1, max_length=200),
    order: int = Field(default=0, description="排序号"),
    status: str = Field(default="pending", description="状态：pending/in_progress/done/blocked"),
) -> str:
    return _fmt(await _request("POST", f"/tasks/{task_id}/subtasks", body={"title": title, "order": order, "status": status}))


@_tool(name="taskhub_update_subtask", title="更新清单项状态", method="PATCH", path="/tasks/{task_id}/subtasks/{subtask_id}", read_only=False, destructive=False, desc="更新清单项的标题/排序/状态。")
async def taskhub_update_subtask(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    subtask_id: str = Field(description="清单项唯一标识", min_length=1),
    status: str | None = Field(default=None, description="状态：pending/in_progress/done/blocked"),
    title: str | None = Field(default=None, description="标题"),
    order: int | None = Field(default=None, description="排序号"),
) -> str:
    body: dict[str, Any] = {k: v for k, v in {"title": title, "order": order, "status": status}.items() if v is not None}
    return _fmt(await _request("PATCH", f"/tasks/{task_id}/subtasks/{subtask_id}", body=body))


@_tool(name="taskhub_delete_subtask", title="删除清单项", method="DELETE", path="/tasks/{task_id}/subtasks/{subtask_id}", read_only=False, destructive=True, desc="删除一个清单项（不可恢复）。**服务端 destructive 门控要求管理面凭据（F-004 第 3 步）：执行 agent 调用收到明确 HTTP 403，由人/前端完成。**")
async def taskhub_delete_subtask(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    subtask_id: str = Field(description="子任务唯一标识", min_length=1),
) -> str:
    return _fmt(await _request("DELETE", f"/tasks/{task_id}/subtasks/{subtask_id}"))


@_tool(name="taskhub_add_gitref", title="关联 Git 引用", method="POST", path="/tasks/{task_id}/gitrefs", read_only=False, destructive=False, desc="为任务关联一个 Git 引用（分支/commit/PR/tag）。")
async def taskhub_add_gitref(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    ref_type: str = Field(default="branch", description="类型：branch/commit/pr/tag"),
    value: str = Field(description="引用值，如分支名或 commit hash", min_length=1),
    note: str = Field(default="", description="备注"),
) -> str:
    return _fmt(await _request("POST", f"/tasks/{task_id}/gitrefs", body={"ref_type": ref_type, "value": value, "note": note}))


@_tool(name="taskhub_add_history", title="追加执行历史", method="POST", path="/tasks/{task_id}/history", read_only=False, destructive=False, desc="为任务追加一条执行历史事件。")
async def taskhub_add_history(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    type: str = Field(description="事件类型：created/claimed/heartbeat/result/discussion/...", max_length=50),
    payload: str | None = Field(default=None, description="JSON 字符串格式的附加数据"),
) -> str:
    import json as _json
    try:
        p = _json.loads(payload) if payload else None
    except Exception:
        p = {"raw": payload}
    return _fmt(await _request("POST", f"/tasks/{task_id}/history", body={"type": type, "payload": p}))


@_tool(name="taskhub_add_discussion", title="回写讨论结果", method="POST", path="/tasks/{task_id}/discussions", read_only=False, destructive=False, desc="agent 将任务拉回独立会话讨论后，回写摘要与结论到任务。")
async def taskhub_add_discussion(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    topic: str = Field(description="讨论主题", min_length=1, max_length=200),
    agent: str = Field(default="", description="发起讨论的 agent 名称", max_length=64),
    summary: str = Field(default="", description="讨论摘要"),
    conclusions: str = Field(default="", description="结论（非空则标记 closed）"),
    stage: str = Field(default="brainstorming", description="讨论发生的研发阶段：brainstorming/design/planning/review/..."),
    messages: list | None = Field(default=None, description="消息列表：[{author, role, content}]"),
) -> str:
    body: dict[str, Any] = {"topic": topic, "agent": agent, "summary": summary,
            "conclusions": conclusions, "stage": stage, "messages": messages or []}
    return _fmt(await _request("POST", f"/tasks/{task_id}/discussions", body=body))


@_tool(name="taskhub_advance_stage", title="推进研发阶段", method="POST", path="/tasks/{task_id}/stage", read_only=False, destructive=False, desc="推进任务到下一研发阶段，需带对应产出物。")
async def taskhub_advance_stage(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    target_stage: str = Field(description="目标阶段：design/planning/ready/review/done/cancelled"),
    spec_path: str | None = Field(default=None, description="设计文档路径（进 design 必填）"),
    plan_path: str | None = Field(default=None, description="计划文档路径（进 planning 必填）"),
    review_result: str | None = Field(default=None, description="审查结论（进 done 必填）"),
    doc_paths: dict | None = Field(default=None, description="文档路径映射（kind -> 路径），可与 spec_path/plan_path 混用"),
    force: bool = Field(default=False, description="跳过文档生命周期门控（契约/文档未达 required 状态也强行推进），会留痕"),
    evidence: dict | None = Field(default=None, description="完成证据（进 done 时使用）"),
) -> str:
    body: dict[str, Any] = {"target_stage": target_stage}
    if spec_path is not None:
        body["spec_path"] = spec_path
    if plan_path is not None:
        body["plan_path"] = plan_path
    if review_result is not None:
        body["review_result"] = review_result
    if doc_paths is not None:
        body["doc_paths"] = doc_paths
    if force:
        body["force"] = True
    if evidence is not None:
        body["evidence"] = evidence
    return _fmt(await _request("POST", f"/tasks/{task_id}/stage", body=body))


@_tool(name="taskhub_move_to_stage", title="任意移动到目标阶段", method="POST", path="/tasks/{task_id}/stage/move", read_only=False, destructive=False, desc="任意跳转到目标阶段（不要求相邻），保留终态保护与产出物校验。")
async def taskhub_move_to_stage(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    target_stage: str = Field(description="目标阶段：brainstorming/design/planning/ready/implementing/review/done/cancelled"),
    spec_path: str | None = Field(default=None, description="设计文档路径（目标为 design 时必填）"),
    plan_path: str | None = Field(default=None, description="计划文档路径（目标为 planning 时必填）"),
    review_result: str | None = Field(default=None, description="审查结论（目标为 done 时必填）"),
    doc_paths: dict | None = Field(default=None, description="文档路径映射（kind -> 路径），可与 spec_path/plan_path 混用"),
    force: bool = Field(default=False, description="跳过文档生命周期门控（契约/文档未达 required 状态也强行跳转），会留痕"),
) -> str:
    body: dict[str, Any] = {"target_stage": target_stage}
    if spec_path is not None:
        body["spec_path"] = spec_path
    if plan_path is not None:
        body["plan_path"] = plan_path
    if review_result is not None:
        body["review_result"] = review_result
    if doc_paths is not None:
        body["doc_paths"] = doc_paths
    if force:
        body["force"] = True
    return _fmt(await _request("POST", f"/tasks/{task_id}/stage/move", body=body))


@_tool(name="taskhub_cancel_task", title="取消任务", method="DELETE", path="/tasks/{task_id}", read_only=False, destructive=True, desc="取消一个排队中的任务（标记为 cancelled）。**服务端 destructive 门控要求管理面凭据（F-004 第 3 步）：执行 agent 调用收到明确 HTTP 403，由人/前端完成。**")
async def taskhub_cancel_task(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    reason: str = Field(default="manual", description="取消原因枚举：manual/duplicate/obsolete/superseded/policy/other"),
    detail: str = Field(default="", description="可选自由文本补充说明（写入事件 payload.detail）"),
) -> str:
    q = f"?reason={quote(reason, safe='')}"
    if detail:
        q += f"&detail={quote(detail, safe='')}"
    return _fmt(await _request("DELETE", f"/tasks/{task_id}{q}"))


@_tool(name="taskhub_retry_task", title="重试任务", method="POST", path="/tasks/{task_id}/retry", read_only=False, destructive=False, desc="手动重试一个已失败或退避中的任务，立即重入 queued/ready。")
async def taskhub_retry_task(
    task_id: str = Field(description="任务唯一标识", min_length=1),
) -> str:
    return _fmt(await _request("POST", f"/tasks/{task_id}/retry", body={}))


@_tool(name="taskhub_add_idea", title="记录想法/需求", method="POST", path="/ideas", read_only=False, destructive=False, desc="把用户的一个想法/需求记录下来（状态 new），后续可开会讨论、拆解为任务。")
async def taskhub_add_idea(
    title: str = Field(description="想法/需求标题", min_length=1, max_length=200),
    description: str = Field(default="", description="详细描述", max_length=4000),
    project: str = Field(default="", description="关联项目名", max_length=200),
    labels: list | None = Field(default=None, description="标签列表"),
) -> str:
    return _fmt(await _request("POST", "/ideas", body={"title": title, "description": description, "project": project, "labels": labels or []}))


@_tool(name="taskhub_ideas", title="查看想法列表", method="GET", path="/ideas", read_only=True, destructive=False, desc="列出想法/需求（含状态），供用户随时回顾和管理。")
async def taskhub_ideas(
    status: str | None = Field(default=None, description="状态过滤：new/fermenting/formed/broken_down/archived/cancelled"),
) -> str:
    params = {"status": status} if status else None
    return _fmt(await _request("GET", "/ideas", params=params))


@_tool(name="taskhub_update_idea", title="更新想法/需求", method="PATCH", path="/ideas/{idea_id}", read_only=False, destructive=False, desc="更新想法内容或推进其状态（发酵/成形/已拆解），体现需求演进过程。")
async def taskhub_update_idea(
    idea_id: str = Field(description="想法唯一标识", min_length=1),
    title: str | None = Field(default=None, description="标题"),
    description: str | None = Field(default=None, description="描述"),
    status: str | None = Field(default=None, description="状态：new/fermenting/formed/broken_down/archived/cancelled"),
    change_reason: str | None = Field(default=None, description="变更原因（写入版本历史与变更跟踪任务）"),
    versioning: str | None = Field(default=None, description="版本策略：full/history_only/none（缺省由后端决定，默认 full）"),
    track_change: bool | None = Field(default=None, description="是否生成/更新变更跟踪任务（缺省由后端决定，默认 true）"),
) -> str:
    if status is not None:
        return _fmt(await _request("POST", f"/ideas/{idea_id}/status", body={"status": status}))
    body: dict[str, Any] = {}
    if title is not None:
        body["title"] = title
    if description is not None:
        body["description"] = description
    if change_reason is not None:
        body["change_reason"] = change_reason
    if versioning is not None:
        body["versioning"] = versioning
    if track_change is not None:
        body["track_change"] = track_change
    return _fmt(await _request("PATCH", f"/ideas/{idea_id}", body=body))


@_tool(name="taskhub_open_discussion", title="打开讨论会话", method="POST", path="/discussions", read_only=False, destructive=False, desc="针对某个想法或任务开启一个讨论会话，用户与 agent 可双向发消息。可指定 mode=review 开结构化评审（roles 必填）。")
async def taskhub_open_discussion(
    topic: str = Field(description="讨论主题", min_length=1, max_length=200),
    idea_id: str = Field(default="", description="绑定想法 id（idea 或 task 至少一个）", max_length=64),
    task_id: str = Field(default="", description="绑定任务 id（idea 或 task 至少一个）", max_length=64),
    agent: str = Field(default="", description="发起方 agent 名称", max_length=64),
    stage: str = Field(default="brainstorming", description="研发阶段：brainstorming/design/planning/review/..."),
    mode: str = Field(default="free", description="讨论模式：free=自由讨论 / review=结构化评审（roles 必填）"),
    roles: list[str] | None = Field(default=None, description="评审视角标签，如 [\"产品\",\"技术\",\"红队\"]（mode=review 时必填）"),
) -> str:
    body: dict[str, Any] = {"topic": topic, "idea_id": idea_id, "task_id": task_id,
            "agent": agent, "stage": stage, "mode": mode}
    if roles is not None:
        body["roles"] = roles
    return _fmt(await _request("POST", "/discussions", body=body))


@_tool(name="taskhub_discussion_messages", title="查看讨论消息", method="GET", path="/discussions", read_only=True, destructive=False, desc="读取讨论内容（含用户提问/agent 回复），用于加入或续接讨论。")
async def taskhub_discussion_messages(
    discussion_id: str | None = Field(default=None, description="讨论 id（或用 idea_id/task_id 拉取该对象的讨论）", max_length=64),
    idea_id: str | None = Field(default=None, description="按想法查看其全部讨论", max_length=64),
    task_id: str | None = Field(default=None, description="按任务查看其全部讨论", max_length=64),
) -> str:
    if discussion_id:
        return _fmt(await _request("GET", f"/discussions/{discussion_id}"))
    if idea_id:
        return _fmt(await _request("GET", "/discussions", params={"ref_type": "idea", "ref_id": idea_id}))
    if task_id:
        return _fmt(await _request("GET", "/discussions", params={"ref_type": "task", "ref_id": task_id}))
    return _fmt({"error": "provide discussion_id or idea_id or task_id"})


@_tool(name="taskhub_reply_discussion", title="讨论回消息", method="POST", path="/discussions/{discussion_id}/messages", read_only=False, destructive=False, desc="在讨论会话中发一条消息（agent 回复或向用户提问 role=ask）。")
async def taskhub_reply_discussion(
    discussion_id: str = Field(description="讨论唯一标识", min_length=1),
    content: str = Field(description="消息内容", min_length=1, max_length=4000),
    role: str = Field(default="agent", description="角色：user/agent/ask"),
    author: str = Field(default="", description="发言人", max_length=64),
) -> str:
    body: dict[str, Any] = {"content": content, "role": role, "author": author}
    return _fmt(await _request("POST", f"/discussions/{discussion_id}/messages", body=body))


@_tool(name="taskhub_close_discussion", title="关闭讨论", method="POST", path="/discussions/{discussion_id}/close", read_only=False, destructive=False, desc="结束讨论并回写结论，供后续拆解任务参考。mode=review 的讨论须传结构化 review（风险/分歧/建议/决策/行动项），缺项 422。")
async def taskhub_close_discussion(
    discussion_id: str = Field(description="讨论唯一标识", min_length=1),
    conclusions: str = Field(description="讨论结论", max_length=4000),
    summary: str = Field(default="", description="讨论摘要"),
    review: dict | None = Field(default=None, description="结构化评审结果（mode=review 必填）：{risks:[...], divergences:'...', suggestions:'...', decisions:[...], action_items:[{id,owner,action,due,status,task_id}]}"),
) -> str:
    body: dict[str, Any] = {"conclusions": conclusions, "summary": summary}
    if review is not None:
        body["review"] = review
    return _fmt(await _request("POST", f"/discussions/{discussion_id}/close", body=body))


@_tool(name="taskhub_poll_events", title="增量订阅全局事件", method="GET", path="/events", read_only=True, destructive=False, desc="增量订阅全局变更事件（建任务、领取、心跳、完成、阶段推进、想法、讨论等都会产生）。")
async def taskhub_poll_events(
    seq: int = Field(default=0, ge=0, description="上次消费的 seq；0 表示从头订阅全部（分页取回，每页最多 200 条）"),
) -> str:
    params = {"after_seq": seq}
    return _fmt(await _request("GET", "/events", params=params))


@_tool(name="taskhub_breakdown_idea", title="把想法拆解为任务集", method="POST", path="/ideas/{idea_id}/breakdown", read_only=False, destructive=False, desc="把一个已成形想法拆解为多个任务，子任务用 ref 互相引用依赖。")
async def taskhub_breakdown_idea(
    idea_id: str = Field(description="想法唯一标识", min_length=1),
    tasks: list = Field(description="任务列表，每项含 title/ref/depends_on/priority 等字段"),
) -> str:
    body: dict[str, Any] = {"tasks": tasks}
    return _fmt(await _request("POST", f"/ideas/{idea_id}/breakdown", body=body))


@_tool(name="taskhub_review_idea", title="获取想法评审上下文", method="GET", path="/ideas/{idea_id}", read_only=True, destructive=False, desc="返回想法详情 + 讨论 + 最近轨迹 + 4 项判定清单，供评审 agent 使用。")
async def taskhub_review_idea(
    idea_id: str = Field(description="想法唯一标识", min_length=1),
) -> str:
    detail = await _request("GET", f"/ideas/{idea_id}")
    if "error" in detail:
        return _fmt(detail)
    hist = await _request("GET", f"/ideas/{idea_id}/history", params={"page": 1, "page_size": 20})
    items = hist.get("items", []) if "error" not in hist else []
    return _fmt({
        "idea": detail,
        "discussion_count": len(detail.get("discussions", [])),
        "recent_history": items,
        "checklist": [
            "1) 描述是否完整（背景/目标/边界）？",
            "2) 讨论是否活跃（消息数与结论）？",
            "3) 存活时长是否足够发酵？",
            "4) 是否与既有想法/任务重复？",
        ],
        "recommend_options": ["nothing", "ferment", "form", "archive"],
    })


@_tool(name="taskhub_submit_review", title="提交想法评审结论", method="POST", path="/ideas/{idea_id}/review", read_only=False, destructive=False, desc="提交评审结论。状态推进 + kind=review 轨迹 + 评审元数据在同一事务内完成。")
async def taskhub_submit_review(
    idea_id: str = Field(description="想法唯一标识", min_length=1),
    recommend: str = Field(description="评审结论：nothing/ferment/form/archive（hub 只推进当前状态下一档）"),
    reasoning: str = Field(default="", description="评审依据/决策摘要"),
) -> str:
    body: dict[str, Any] = {"recommend": recommend, "reasoning": reasoning, "actor": "agent"}
    return _fmt(await _request("POST", f"/ideas/{idea_id}/review", body=body))


@_tool(name="taskhub_idea_history", title="查询想法完整轨迹", method="GET", path="/ideas/{idea_id}/history", read_only=True, destructive=False, desc="查询想法的评审/流转/讨论/操作完整轨迹（时间线，新的在前）。")
async def taskhub_idea_history(
    idea_id: str = Field(description="想法唯一标识", min_length=1),
    page: int = Field(default=1, ge=1, description="页码"),
    page_size: int = Field(default=50, ge=1, le=200, description="每页条数"),
) -> str:
    return _fmt(await _request("GET", f"/ideas/{idea_id}/history", params={"page": page, "page_size": page_size}))


@_tool(name="taskhub_gate_status", title="查看想法生产闸门状态", method="GET", path="/ideas/gate/status", read_only=True, destructive=False, desc="获取当前闸门状态：加权总分、等级、INBOX/NEW 计数、评审带宽、配置阈值。")
async def taskhub_gate_status() -> str:
    return _fmt(await _request("GET", "/ideas/gate/status"))


@_tool(name="taskhub_force_generate", title="强制触发想法生成", method="POST", path="/ideas/gate/force-generate", read_only=False, destructive=True, desc="强制触发每日灵感生成（绕过闸门，留痕审计）。Body 可选: {\"reason\": \"...\"}。**MCP 客户端默认拦截，服务端 destructive 门控也要求管理面凭据（MIO_MCP_ALLOW_DESTRUCTIVE=1 只放宽 MCP 客户端层，服务端不认）——执行 agent 调用收到明确 HTTP 403，由人/运维执行。**")
async def taskhub_force_generate(
    job_id: str = Field(default="1271eac5", description="定时任务 id"),
    reason: str = Field(default="", description="强制生成理由（审计留痕）"),
) -> str:
    body: dict[str, Any] = {"reason": reason} if reason else {}
    return _fmt(await _request("POST", f"/ideas/gate/force-generate?job_id={job_id}", body=body))


@_tool(name="taskhub_list_inbox", title="列出 INBOX 想法", method="GET", path="/ideas/inbox", read_only=True, destructive=False, desc="列出收集箱中的想法（批量初筛入口）。")
async def taskhub_list_inbox(
    limit: int = Field(default=100, ge=1, le=500),
    offset: int = Field(default=0, ge=0),
) -> str:
    return _fmt(await _request("GET", "/ideas/inbox", params={"limit": limit, "offset": offset}))


@_tool(name="taskhub_triage_idea", title="人工初筛想法", method="POST", path="/ideas/{idea_id}/triage", read_only=False, destructive=False, desc="人工初筛：promote(晋升到 NEW)/archive(归档)/defer(暂留 INBOX)。")
async def taskhub_triage_idea(
    idea_id: str = Field(description="想法唯一标识", min_length=1),
    action: str = Field(description="动作：promote|archive|defer"),
    actor: str = Field(default="user", description="操作者"),
) -> str:
    body: dict[str, Any] = {"action": action, "actor": actor}
    return _fmt(await _request("POST", f"/ideas/{idea_id}/triage", body=body))


@_tool(name="taskhub_batch_triage", title="批量初筛想法", method="POST", path="/ideas/batch-triage", read_only=False, destructive=False, desc="批量初筛多条想法。Body: {\"idea_ids\": [...], \"action\": \"promote|archive|defer\", \"actor\": \"user\"}")
async def taskhub_batch_triage(
    idea_ids: list = Field(description="想法 ID 列表"),
    action: str = Field(description="动作：promote|archive|defer"),
    actor: str = Field(default="user", description="操作者"),
) -> str:
    body: dict[str, Any] = {"idea_ids": idea_ids, "action": action, "actor": actor}
    return _fmt(await _request("POST", "/ideas/batch-triage", body=body))


@_tool(name="taskhub_log_deviation", title="记录偏离", method="POST", path="/tasks/{task_id}/deviations", read_only=False, destructive=False, desc="记录实现与规格的偏离；high/critical 默认 open，需决策后才能完成。")
async def taskhub_log_deviation(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    description: str = Field(description="偏离描述", min_length=1),
    severity: str = Field(default="medium", description="low|medium|high|critical"),
    spec_ref: str | None = Field(default=None, description="规格引用"),
    attempted_fix: str | None = Field(default=None, description="已尝试的修复"),
    proposed_fix: str | None = Field(default=None, description="建议修复"),
    requires_user_decision: bool = Field(default=False, description="是否需要用户决策"),
) -> str:
    body: dict[str, Any] = {"description": description, "severity": severity,
            "requires_user_decision": requires_user_decision}
    if spec_ref is not None:
        body["spec_ref"] = spec_ref
    if attempted_fix is not None:
        body["attempted_fix"] = attempted_fix
    if proposed_fix is not None:
        body["proposed_fix"] = proposed_fix
    return _fmt(await _request("POST", f"/tasks/{task_id}/deviations", body=body))


@_tool(name="taskhub_resolve_deviation", title="解决偏离", method="POST", path="/tasks/{task_id}/deviations/{dev_id}/resolve", read_only=False, destructive=False, desc="解决偏离：accepted 需 decision_ref + decided_by；rejected/fixed 需 resolution。")
async def taskhub_resolve_deviation(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    dev_id: str = Field(description="偏离 id，如 D-1", min_length=1),
    status: str = Field(description="accepted|rejected|fixed"),
    resolution: str | None = Field(default=None, description="解决说明"),
    decision_ref: str | None = Field(default=None, description="决策引用，如 discussion:abc"),
    decided_by: str | None = Field(default=None, description="决策人"),
) -> str:
    body: dict[str, Any] = {"status": status}
    if resolution is not None:
        body["resolution"] = resolution
    if decision_ref is not None:
        body["decision_ref"] = decision_ref
    if decided_by is not None:
        body["decided_by"] = decided_by
    return _fmt(await _request("POST", f"/tasks/{task_id}/deviations/{dev_id}/resolve",
                               body=body))


@_tool(name="taskhub_confirm_high_risk", title="高风险确认", method="POST", path="/tasks/{task_id}/confirm", read_only=False, destructive=False, desc="记录高风险任务的人工确认；确认人不能等于最近执行 agent。")
async def taskhub_confirm_high_risk(
    task_id: str = Field(description="任务唯一标识", min_length=1),
    confirmed_by: str = Field(description="确认人", min_length=1),
    note: str | None = Field(default=None, description="确认备注"),
    scope: str = Field(default="high_risk", description="确认范围"),
) -> str:
    body: dict[str, Any] = {"confirmed_by": confirmed_by, "scope": scope}
    if note is not None:
        body["note"] = note
    return _fmt(await _request("POST", f"/tasks/{task_id}/confirm", body=body))


@_tool(name="taskhub_review_extract", title="提取文档评审点", method="POST", path="/reviews/extract", read_only=False, destructive=False, desc="研发评审会第 1 步：对任务的 requirement/spec/api/decision 文档跑规则提取，逐条铺评审点（H2→H3→H4→表格行/列表项），落 review_point 表并返回候选点。机器负责找得到、定位准，人负责做减法。⚠️ 只提取候选，不代表发现问题；不要替用户判断哪些重要。")
async def taskhub_review_extract(
    task_id: str = Field(description="任务 id（8 位十六进制）", min_length=1, max_length=32),
    kinds: str = Field(default="", description='文档类型 JSON 数组字符串，如 ["spec","api"]；留空取 requirement/spec/api/decision 四类', max_length=512),
) -> str:
    import json as _json
    body: dict = {"task_id": task_id}
    if kinds.strip():
        try:
            body["kinds"] = _json.loads(kinds)
        except Exception:
            return _fmt({"error": "kinds 必须是 JSON 数组字符串，如 [\"spec\",\"api\"]"})
    return _fmt(await _request("POST", "/reviews/extract", body=body))


@_tool(name="taskhub_review_points", title="列出评审点", method="GET", path="/reviews/points", read_only=True, destructive=False, desc="研发评审会第 2 步：按 task 列出评审点，可按 status（candidate/shortlisted/discussing/resolved/rejected/deferred）/kind/cluster_id 筛选与分页。把结果渲染成表格（ID｜类型｜风险｜命题｜状态）交给用户勾选，不要自己批量勾选。")
async def taskhub_review_points(
    task_id: str = Field(description="任务 id", min_length=1, max_length=32),
    status: str = Field(default="", description="状态筛选（可选）", max_length=32),
    kind: str = Field(default="", description="类型筛选（可选）", max_length=32),
    page: int = Field(default=1, ge=1, le=1000, description="页码"),
    size: int = Field(default=50, ge=1, le=200, description="每页条数"),
) -> str:
    params = {"task_id": task_id, "page": page, "size": size}
    if status:
        params["status"] = status
    if kind:
        params["kind"] = kind
    return _fmt(await _request("GET", "/reviews/points", params=params))


@_tool(name="taskhub_review_shortlist", title="勾选评审点入会", method="PATCH", path="/reviews/points/{point_id}/shortlist", read_only=False, destructive=False, desc="把候选点纳入或移出待评清单（selected=true/false）。⚠️ 勾哪些点必须由用户决定；agent 只在用户明确点选后调用，不要自作主张批量入会。")
async def taskhub_review_shortlist(
    point_id: str = Field(description="评审点 ID，如 RP-a20f3f9f-01", min_length=1),
    selected: bool = Field(description="true=入会，false=移出"),
) -> str:
    return _fmt(await _request("PATCH", f"/reviews/points/{quote(point_id, safe='')}/shortlist",
                               body={"selected": selected}))


@_tool(name="taskhub_review_decide", title="逐条裁决评审点", method="POST", path="/reviews/points/{point_id}/decide", read_only=False, destructive=False, desc="研发评审会核心：对单点执行六动作 confirm/amend/reject/decide/test/defer。reject/defer 的 rationale 必填且 ≥8 字；decide 时 options 必填（会创建 Decision 实体，source=RP-id）。⚠️ 结论必须由用户逐条给出，agent 只负责按用户原话传参，不自行裁决；终态点再操作会 409。")
async def taskhub_review_decide(
    point_id: str = Field(description="评审点 ID", min_length=1),
    action: str = Field(description="confirm/amend/reject/decide/test/defer"),
    rationale: str = Field(default="", description="理由（reject/defer 必填，≥8 字）", max_length=2048),
    options: str = Field(default="", description='action=decide 时的选项 JSON 数组，如 [{"label":"接入认证"}]', max_length=4096),
    reviewer: str = Field(default="user", description="裁决人", max_length=64),
) -> str:
    import json as _json
    body: dict = {"action": action, "reviewer": reviewer}
    if rationale:
        body["rationale"] = rationale
    if options.strip():
        try:
            body["options"] = _json.loads(options)
        except Exception:
            return _fmt({"error": "options 必须是 JSON 数组字符串"})
    return _fmt(await _request("POST", f"/reviews/points/{quote(point_id, safe='')}/decide", body=body))


@_tool(name="taskhub_review_meeting", title="开启/关闭研发评审会", method="POST", path="/reviews/meetings/open", read_only=False, destructive=False, desc="开评审会：创建 Discussion(mode=review) 容器，把 shortlist 点置 discussing 并写消息。关评审会：需所有点终态 + review 五段（risks≥1/divergences/suggestions/decisions≥2/action_items≥1），写 TaskReview + Subtask，不改文档状态。⚠️ 关会结论由用户给，agent 不自行拍板。")
async def taskhub_review_meeting(
    op: str = Field(description="open=开会 / close=关会"),
    task_id: str = Field(default="", description="开会时的任务 id", max_length=32),
    discussion_id: str = Field(default="", description="关会时的会议 id", max_length=32),
    roles: str = Field(default='["product"]', description='开会的角色 JSON 数组，子集 of product/tech/redteam/qa', max_length=256),
    decision: str = Field(default="", description="关会结论 approve/reject/comment", max_length=32),
    summary: str = Field(default="", description="关会纪要摘要（approve/reject 需 ≥8 字）", max_length=2048),
    review: str = Field(default="", description="关会五段 JSON 对象字符串", max_length=8192),
) -> str:
    import json as _json
    if op == "open":
        if not task_id:
            return _fmt({"error": "op=open 时 task_id 必填"})
        try:
            roles_val = _json.loads(roles)
        except Exception:
            return _fmt({"error": "roles 必须是 JSON 数组字符串"})
        return _fmt(await _request("POST", "/reviews/meetings/open",
                                   body={"task_id": task_id, "roles": roles_val}))
    if op == "close":
        if not discussion_id:
            return _fmt({"error": "op=close 时 discussion_id 必填"})
        body: dict = {"decision": decision, "summary": summary}
        if review.strip():
            try:
                body["review"] = _json.loads(review)
            except Exception:
                return _fmt({"error": "review 必须是 JSON 对象字符串"})
        return _fmt(await _request("POST", f"/reviews/meetings/{quote(discussion_id, safe='')}/close",
                                   body=body))
    return _fmt({"error": "op 须为 open 或 close"})


@_tool(name="taskhub_review_write_back", title="写回评审决策记录到原文档", method="POST", path="/reviews/{task_id}/write-back", read_only=False, destructive=False, desc="研发评审会收尾：把已裁决（采纳/驳回/暂缓）的评审点按 kind 汇总成「评审决策记录」表格，幂等写回原文档（同章节重复写会替换不叠加）。理由取用户批注原话。⚠️ 写回会修改原文档正文，必须由用户明确要求后调用；写回前先确认该裁决的点已是用户拍板的结论。")
async def taskhub_review_write_back(
    task_id: str = Field(description="任务 id", min_length=1, max_length=32),
    kinds: str = Field(default="", description='文档类型 JSON 数组字符串，如 ["requirement","spec"]；留空写回所有有终态点的 kind', max_length=512),
    reviewer: str = Field(default="user", description="裁决人", max_length=64),
) -> str:
    import json as _json
    body: dict = {"reviewer": reviewer}
    if kinds.strip():
        try:
            body["kinds"] = _json.loads(kinds)
        except Exception:
            return _fmt({"error": "kinds 必须是 JSON 数组字符串，如 [\"requirement\",\"spec\"]"})
    return _fmt(await _request("POST", f"/reviews/{quote(task_id, safe='')}/write-back", body=body))


def main():
    mcp.run()


if __name__ == "__main__":
    main()
