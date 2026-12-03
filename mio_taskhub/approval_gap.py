"""审批前查漏关卡（Pre-approval Gap Gate）核心引擎。

核心命题：**沉默 = UNCOVERED，默认不可批准**。质量分 100 只说明结构达标，
不代表「我对需求的理解没有遗漏」。本模块只做判定与留痕，不改任何既有门控规则。

公开 API（接入层按此签名调用）：
  QIDS / HARD_QIDS / EXPLICIT_QIDS / HINT_QIDS   29 条规则元数据
  compute_sha(text)                             sha256 指纹
  gap_review_default()                          doc_statuses[kind].gap_review 默认值
  ensure_gap_review(statuses, kind, sha)        就地初始化 / sha 漂移回落
  run_checks(db, t, kind, sha, docs)            执行 29 条，返回 {qid: item}
  derive_verdict(items)                         CLEARED / HARD_FAIL / OBJECTED / UNCOVERED
  force_allowed(verdict, items)                 事实冲突与机器 FAIL 不可 force 绕过
  gate_mode(task=None)                          block / warn / off（默认 block）
  snapshot_payload(db, t, kind)                 GET snapshot 的响应体（不落库）

不占 QID 编号的开关：
  MIO_GAP_SELF_REVIEW=allow|deny  deny 时审阅人==状态推进人 → 确认不计入有效证据
  set_gap_actor(actor)            由接入层注入当前登录人（未注入时退化为 reviewer 比对）

工程适配（Q6.4）：服务端读不到本地 git hook 运行记录，改为判定服务端可判证据。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from pathlib import Path

from mio_taskhub.utils import _now

# ── 29 条规则元数据（hard 19 / explicit 9 / hint 1）──────────────────────
# 每条锚定规格 §4.1~§4.7 的 Gxx 与代码位置；hint 只有 Q7.4，永不参与 verdict。
QIDS: dict[str, dict] = {
    # Q1 需求理解（5）
    'Q1.1': {'type': 'explicit', 'category': '需求理解', 'title': '验收标准可验收性',
             'g_ref': 'G01', 'code_pos': 'doc_quality.py:23',
             'hint': '逐条确认 Given-When-Then 或清单式、可独立判定'},
    'Q1.2': {'type': 'explicit', 'category': '需求理解', 'title': '明确写出非目标',
             'g_ref': 'G01', 'code_pos': 'doc_quality.py:23',
             'hint': '检查「目标与非目标」章节有明确排除项，不能只有目标'},
    'Q1.3': {'type': 'hard', 'category': '需求理解', 'title': 'FR↔TC 追溯无遗漏',
             'g_ref': 'G07', 'code_pos': 'task_documents.py:883',
             'hint': 'fr_total>0 且 fr_uncovered=[]；空集一律 FAIL'},
    'Q1.4': {'type': 'explicit', 'category': '需求理解', 'title': '模糊词给出可判定阈值',
             'g_ref': 'G01', 'code_pos': 'doc_quality.py:23',
             'hint': '模糊词须给出可判定阈值，不能只写「优化/尽快」'},
    'Q1.5': {'type': 'explicit', 'category': '需求理解', 'title': '确认内容已验而非结构达标',
             'g_ref': 'G12', 'code_pos': 'task_documents.py:897',
             'hint': '勾选内容已验并填写非空 scope；质量分 100 不等于理解无遗漏'},
    # Q2 决策与偏差（4）
    'Q2.1': {'type': 'hard', 'category': '决策与偏差', 'title': 'D 表存在且 requirement 为权威源',
             'g_ref': 'G03', 'code_pos': 'task_documents.py:801',
             'hint': 'requirement 的待拍板决策表须存在且 rows>0；无 D 表视为未覆盖'},
    'Q2.2': {'type': 'hard', 'category': '决策与偏差', 'title': '无 open 决策挂在该任务',
             'g_ref': 'G03', 'code_pos': 'task_documents.py:968',
             'hint': 'Decision 表中本任务不能有 status=open 的记录'},
    'Q2.3': {'type': 'explicit', 'category': '决策与偏差', 'title': '偏差已处置',
             'g_ref': 'G03', 'code_pos': 'completion_gate.py:414',
             'hint': '每条 deviation 人已给结论，不能只登记不裁决'},
    'Q2.4': {'type': 'hard', 'category': '决策与偏差', 'title': '跨文档 D 编号一致',
             'g_ref': 'G03', 'code_pos': 'task_documents.py:866',
             'hint': 'checked=True 且 errors=[]；checked=False 静默跳过视为 FAIL'},
    # Q3 评审与讨论（4）
    'Q3.1': {'type': 'hard', 'category': '评审与讨论', 'title': '讨论已关闭且有结论',
             'g_ref': 'G05', 'code_pos': 'task_stages.py:508',
             'hint': 'len(discussions)>0 且全部 status=closed 且结论非空；「有一条就算」作废'},
    'Q3.2': {'type': 'hard', 'category': '评审与讨论', 'title': '阶段推进必经本关卡',
             'g_ref': 'G05', 'code_pos': 'task_stages.py:579',
             'hint': 'move_to_stage 须接入本关卡；源码扫描 approval_gap/_preapproval 调用'},
    'Q3.3': {'type': 'explicit', 'category': '评审与讨论', 'title': '评审点逐条闭环',
             'g_ref': 'G04', 'code_pos': 'task_documents.py:919',
             'hint': '人确认评审点已逐条 closed'},
    'Q3.4': {'type': 'explicit', 'category': '评审与讨论', 'title': '自动提取失败已处理',
             'g_ref': 'G04', 'code_pos': 'task_documents.py:929',
             'hint': '无 review_auto_extract_failed 事件，或人已确认手工补录'},
    # Q4 依赖与前置（4）
    'Q4.1': {'type': 'hard', 'category': '依赖与前置', 'title': '所有依赖已满足',
             'g_ref': 'G10', 'code_pos': 'dependency.py:14',
             'hint': 'all(dependency_satisfied(dep) for dep in task_deps)'},
    'Q4.2': {'type': 'hard', 'category': '依赖与前置', 'title': '依赖 JSON 可解析',
             'g_ref': 'G10', 'code_pos': 'dependency.py:41',
             'hint': '解析异常 → ERROR → FAIL，不得静默置空'},
    'Q4.3': {'type': 'hard', 'category': '依赖与前置', 'title': 'ready 后仍复查依赖',
             'g_ref': 'G10', 'code_pos': 'blockers.py:674',
             'hint': '审批关卡重跑依赖检查；前置 cancelled/failed/dead → FAIL'},
    'Q4.4': {'type': 'hard', 'category': '依赖与前置', 'title': '阻塞子任务清零',
             'g_ref': 'G09', 'code_pos': 'blockers.py:24',
             'hint': 'no Subtask with status=blocked（标「阻塞」的条目）'},
    # Q5 交付与验收（4）
    'Q5.1': {'type': 'explicit', 'category': '交付与验收', 'title': '交付清单完整',
             'g_ref': 'G08', 'code_pos': 'readiness.py:250',
             'hint': 'deliverables 非空且人逐项确认'},
    'Q5.2': {'type': 'hard', 'category': '交付与验收', 'title': '无 blocking 级 issue/blocker',
             'g_ref': 'G09', 'code_pos': 'completion_gate.py:52',
             'hint': 'completion_gate 默认 warn，审批关卡升为 block'},
    'Q5.3': {'type': 'hard', 'category': '交付与验收', 'title': '所有豁免显式',
             'g_ref': 'G09', 'code_pos': 'task_documents.py:906',
             'hint': 'forced/waiver 均带 by/at/reason 三项留痕'},
    'Q5.4': {'type': 'hard', 'category': '交付与验收', 'title': 'doc_paths/deliverables 路径可解析',
             'g_ref': 'G06', 'code_pos': 'doc_paths.py:100',
             'hint': '登记路径须在 workspace 内可解析且文件存在'},
    # Q6 读证与证据（4）
    'Q6.1': {'type': 'hard', 'category': '读证与证据', 'title': 'required_reads 非空声明',
             'g_ref': 'G08', 'code_pos': 'read_evidence.py:118',
             'hint': '空集 → FAIL，不得沿用 passed=True'},
    'Q6.2': {'type': 'explicit', 'category': '读证与证据', 'title': '无需读的依据已确认',
             'g_ref': 'G08', 'code_pos': 'read_evidence.py:118',
             'hint': '若确「无需读」，人给依据并确认'},
    'Q6.3': {'type': 'hard', 'category': '读证与证据', 'title': '读证指纹与当前文档一致',
             'g_ref': 'G07', 'code_pos': 'task_documents.py:903',
             'hint': 'ReadEvidence.document_version / doc_statuses.content_sha 与当前指纹一致'},
    'Q6.4': {'type': 'hard', 'category': '读证与证据', 'title': 'pre-push 校验指纹',
             'g_ref': 'G07', 'code_pos': 'pre_push_runner.py:22',
             'hint': '服务端仅能判定可判证据；非 task-<id> 分支 pre-push 不校验'},
    # Q7 检查器健康（4）
    'Q7.1': {'type': 'hard', 'category': '检查器健康', 'title': '每个检查器执行成功',
             'g_ref': 'G13', 'code_pos': 'readiness.py:264',
             'hint': 'ran and not error；异常 → ERROR → FAIL'},
    'Q7.2': {'type': 'hard', 'category': '检查器健康', 'title': '异常 fail-closed',
             'g_ref': 'G13', 'code_pos': 'claim.py:154',
             'hint': '对齐 claim.py 的 except: return False，异常不得降级为通过'},
    'Q7.3': {'type': 'hard', 'category': '检查器健康', 'title': '空集单列判定',
             'g_ref': 'G13', 'code_pos': 'readiness.py:264',
             'hint': 'fr_total==0 / required_reads==[] / docs==[] / D 表空各自独立 FAIL'},
    'Q7.4': {'type': 'hint', 'category': '检查器健康', 'title': '检查器健康面板',
             'g_ref': 'G13', 'code_pos': 'readiness.py:509',
             'hint': '仅提示，不参与 verdict'},
}

HARD_QIDS: tuple[str, ...] = tuple(q for q, m in QIDS.items() if m['type'] == 'hard')
EXPLICIT_QIDS: tuple[str, ...] = tuple(q for q, m in QIDS.items() if m['type'] == 'explicit')
HINT_QIDS: tuple[str, ...] = tuple(q for q, m in QIDS.items() if m['type'] == 'hint')

# 事实冲突 / 机器失败类 QID：即使 force=true 也不放行（规格 §6.2）
_NON_FORCEABLE_QIDS = ('Q1.3', 'Q2.1', 'Q2.4', 'Q4.2', 'Q7.1', 'Q7.2', 'Q7.3')

# 不占 29 条编号：自审自批的当前状态推进人（由接入层注入）
_current_actor: str | None = None


def set_gap_actor(actor: str | None) -> None:
    """注入当前状态推进人（登录态）。run_checks 前调用；不影响 29 条 QID。"""
    global _current_actor
    _current_actor = actor or None


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _iso_now() -> str:
    return _now().isoformat()


def compute_sha(text: str | None) -> str | None:
    """与 task_documents._commit_status 一致的 sha256 指纹；无正文返回 None。"""
    if text is None:
        return None
    from hashlib import sha256
    return sha256(text.encode('utf-8', errors='replace')).hexdigest()


# ── 载体默认值 ───────────────────────────────────────────────────────────
def gap_review_default() -> dict:
    """doc_statuses[kind].gap_review 的 schema_version=1 默认值。

    所有 explicit 项默认 UNCOVERED；沉默不等于同意。hard 项 machine_result=N/A，
    由 run_checks 每次重新执行覆盖。
    """
    items: dict[str, dict] = {}
    for qid, meta in QIDS.items():
        items[qid] = {
            'state': 'UNCOVERED',
            'kind': meta['type'],
            'machine_result': 'N/A',
            'by': None,
            'at': None,
            'bound_sha': None,
            'scope': None,
            'evidence': None,
            'objection': None,
        }
    return {
        'schema_version': 1,
        'verdict': 'UNCOVERED',
        'content_sha': None,
        'items': items,
        'reviewer': None,
        'reviewed_at': None,
        'scope': None,
        'note': None,
        'checked_at': None,
        'forced': False,
        'forced_by': None,
        'forced_at': None,
        'forced_reason': None,
    }


def ensure_gap_review(statuses: dict, kind: str, current_sha: str | None) -> dict:
    """就地补 schema 缺字段；首次初始化、sha 漂移时回落显式确认。

    - 首次（content_sha is None）：全 items UNCOVERED，绑定 current_sha。
    - sha 漂移：只把 CONFIRMED_CLEAN 回落 UNCOVERED 并清空四项证据，
      verdict 归 UNCOVERED；hard 项的 machine_result 由本次 run_checks 覆盖。
    """
    if not isinstance(statuses, dict):
        statuses = {}
    entry = statuses.get(kind)
    if not isinstance(entry, dict):
        entry = {}
        statuses[kind] = entry
    gr = entry.get('gap_review')
    if not isinstance(gr, dict):
        gr = gap_review_default()
        entry['gap_review'] = gr

    default = gap_review_default()
    for key, val in default.items():
        if key not in gr:
            gr[key] = val
    if not isinstance(gr.get('items'), dict):
        gr['items'] = default['items']
    else:
        for qid, item_default in default['items'].items():
            cur = gr['items'].get(qid)
            if not isinstance(cur, dict):
                gr['items'][qid] = dict(item_default)
            else:
                for k, v in item_default.items():
                    if k not in cur:
                        cur[k] = v

    old_sha = gr.get('content_sha')
    if old_sha is None:
        # 首次初始化：全部 items UNCOVERED（沉默不等于同意，存量也不豁免）
        for item in gr['items'].values():
            item['state'] = 'UNCOVERED'
            item['by'] = None
            item['at'] = None
            item['bound_sha'] = None
            item['scope'] = None
        gr['content_sha'] = current_sha
        gr['verdict'] = 'UNCOVERED'
    elif old_sha != current_sha:
        for item in gr['items'].values():
            if item.get('state') == 'CONFIRMED_CLEAN':
                item['state'] = 'UNCOVERED'
                item['by'] = None
                item['at'] = None
                item['bound_sha'] = None
                item['scope'] = None
        gr['content_sha'] = current_sha
        gr['verdict'] = 'UNCOVERED'
    return gr


# ── 检查器小工具（全部 fail-closed）──────────────────────────────────────
def _try(fn):
    """执行一次检查器；返回 (值, 错误文本)。异常一律被吞成错误文本。"""
    try:
        return fn(), None
    except Exception as e:  # noqa: BLE001 - fail-closed：任何异常都不能算通过
        return None, f'{type(e).__name__}: {str(e)[:200]}'


def _mk(qid: str, state: str, machine: str, evidence, reason) -> dict:
    meta = QIDS[qid]
    return {
        'state': state,
        'kind': meta['type'],
        'machine_result': machine,
        'evidence': evidence,
        'reason': reason,
        'hint': meta['hint'],
        'g_ref': meta['g_ref'],
        'code_pos': meta['code_pos'],
        # 规格 §2.3 的逐项字段固定存在；缺省为 None，保证 snapshot 消费者可安全读取
        'by': None,
        'at': None,
        'bound_sha': None,
        'scope': None,
        'objection': None,
    }


def _hard(qid: str, ok: bool, evidence, reason=None, error=False) -> dict:
    """hard 项：PASS → CONFIRMED_CLEAN；FAIL/ERROR → OBJECTED（机器判定）。

    接入层的 422 blocking 只转发 reason，不转发 evidence；因此把证据摘要并入 reason，
    保证「哪条依赖死了/哪条子任务阻塞」在拦截文案里可见，不 silently 丢信息。
    """
    machine = 'ERROR' if error else ('PASS' if ok else 'FAIL')
    state = 'OBJECTED' if machine != 'PASS' else 'CONFIRMED_CLEAN'
    full = str(reason or '')
    ev_text = evidence if isinstance(evidence, str) else json.dumps(evidence, ensure_ascii=False) if evidence else ''
    if ev_text:
        full = f'{full}；证据：{ev_text[:300]}'.strip('；')
    return _mk(qid, state, machine, evidence, full)


def _default_item(qid: str) -> dict:
    meta = QIDS[qid]
    return _mk(qid, 'N/A' if meta['type'] == 'hint' else 'UNCOVERED',
               'N/A', None, None)


def _all_doc_contents(t) -> dict[str, str]:
    """snapshot_payload 内部组装 docs；读取失败的类型直接跳过。"""
    try:
        from mio_taskhub.api.task_documents import _doc_content_of
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, str] = {}
    for k in ('requirement', 'spec', 'api', 'decision', 'test', 'plan'):
        try:
            text = _doc_content_of(t, k)
        except Exception:  # noqa: BLE001
            continue
        if text is not None:
            out[k] = text
    return out


def _stage_gate_integration() -> tuple[bool, str]:
    """Q3.2：运行时判定阶段推进入口是否接入审批关卡。

    不能读源码文件：PyInstaller 打包后 `ts.__file__` 指向不存在的源码路径
    （模块从 PYZ 内嵌字节码加载），源码扫描必然硬失败——这会让打包版
    任何文档都无法批准，且 Q3.2 属事实冲突类 force=true 也不放行。

    改为运行时对象检查，源码环境与打包环境同口径：
      1. task_stages 模块确有 `_preapproval_stage_gate` 函数；
      2. `advance_stage` / `move_to_stage` 的字节码（含嵌套 code object）
         确实引用了该函数——防止「只定义不调用」的假接入。
    """
    try:
        import mio_taskhub.api.task_stages as ts  # noqa: PLC0415

        if getattr(ts, '_preapproval_stage_gate', None) is None:
            return False, 'task_stages 模块无 _preapproval_stage_gate，阶段推进可绕过'

        def _names(co) -> set:
            out = set(co.co_names)
            for c in co.co_consts:
                if hasattr(c, 'co_names'):
                    out |= _names(c)
            return out

        for entry in ('advance_stage', 'move_to_stage'):
            fn = getattr(ts, entry, None)
            if fn is None or not hasattr(fn, '__code__'):
                return False, f'task_stages 无 {entry} 入口，无法确认关卡接入'
            if '_preapproval_stage_gate' not in _names(fn.__code__):
                return False, f'{entry} 未调用 _preapproval_stage_gate，阶段推进可绕过'
        return True, 'advance_stage/move_to_stage 均调用 _preapproval_stage_gate（运行时校验）'
    except Exception as e:  # noqa: BLE001
        # fail-closed：检查器自身异常不得算通过（对齐 Q7.1/Q7.2）
        return False, f'无法判定阶段关卡接入：{type(e).__name__}: {str(e)[:120]}'


def _git_branch(ws: str) -> str | None:
    """返回 workspace 当前分支；非 git 仓库/不可读返回 None。"""
    if not ws or not Path(ws).is_dir():
        return None
    try:
        cp = subprocess.run(
            ['git', 'rev-parse', '--abbrev-ref', 'HEAD'],
            cwd=ws, capture_output=True, text=True, timeout=3, check=False,
        )
    except Exception:  # noqa: BLE001
        return None
    if cp.returncode != 0:
        return None
    return (cp.stdout or '').strip() or None


def run_checks(db, t, kind: str, current_sha: str | None, docs: dict[str, str]) -> dict[str, dict]:
    """执行 29 条规则。hard 项 machine_result ∈ PASS/FAIL/ERROR；explicit/hint 为 N/A。

    返回结构与规格 §5.4 的 items 对齐；额外字段 self_review_denied 仅用于自审自批。
    所有 hard 检查器单独 try/except；任何异常 → ERROR 且按 FAIL 处理（fail-closed）。
    """
    docs = docs or {}
    statuses = getattr(t, 'doc_statuses', None) or {}
    entry = statuses.get(kind) if isinstance(statuses, dict) else None
    gr = (entry or {}).get('gap_review') if isinstance(entry, dict) else None
    gr = gr if isinstance(gr, dict) else gap_review_default()
    stored = gr.get('items') if isinstance(gr.get('items'), dict) else {}

    errors: list[tuple[str, str]] = []

    # ── 共享上下文：每条检查器独立 try/except ────────────────────────────
    from sqlmodel import select

    from mio_taskhub.doc_quality import (check_decision_consistency,
                                         decision_table, traceability)
    from mio_taskhub.models import Decision, Discussion, ReadEvidence, Subtask, SubtaskStatus, Task

    trace, err = _try(lambda: traceability(docs.get('requirement'), docs.get('test')))
    if err:
        errors.append(('Q1.3', err))

    req_table, err = _try(lambda: decision_table(docs.get('requirement') or ''))
    if err:
        errors.append(('Q2.1', err))
    req_table = req_table or {}

    def _open_decisions():
        if db is None:
            raise RuntimeError('db unavailable')
        return list(db.exec(select(Decision).where(
            Decision.task_id == getattr(t, 'id', ''), Decision.status == 'open')).all())

    open_decs, err = _try(_open_decisions)
    if err:
        errors.append(('Q2.2', err))
    open_decs = open_decs or []

    consistency, err = _try(lambda: check_decision_consistency(docs))
    if err:
        errors.append(('Q2.4', err))
    consistency = consistency or {'checked': False, 'errors': [err or 'checker_error']}

    def _discussions():
        if db is None:
            raise RuntimeError('db unavailable')
        return list(db.exec(select(Discussion).where(Discussion.task_id == getattr(t, 'id', ''))).all())

    discs, err = _try(_discussions)
    if err:
        errors.append(('Q3.1', err))
    discs = discs or []

    stage_ok, stage_reason = _stage_gate_integration()

    from mio_taskhub.dependency import dependency_satisfied, task_deps

    deps, err = _try(lambda: task_deps(t))
    if err:
        errors.append(('Q4.1', err))
    deps = deps or []

    # Q4.2：依赖 JSON 必须在本次独立解析；normalize_depends 会吞异常，不能直接拿它判通过
    def _dep_json_ok():
        raw = getattr(t, 'depends_on', None)
        if isinstance(raw, str) and raw.strip().startswith(('[', '{')):
            json.loads(raw)  # 解析失败即抛 → ERROR
        return True
    dep_json_ok, dep_json_err = _try(_dep_json_ok)
    if dep_json_err:
        errors.append(('Q4.2', dep_json_err))

    def _dep_states():
        if db is None:
            raise RuntimeError('db unavailable')
        out = []
        for dep_id in deps or []:
            if not isinstance(dep_id, str) or not dep_id.strip():
                out.append((dep_id, 'invalid', 'invalid'))
                continue
            p = db.get(Task, dep_id)
            if p is None:
                out.append((dep_id, 'missing', 'missing'))
                continue
            p_state = str(getattr(p.state, 'value', getattr(p.state, 'name', p.state)) or '')
            p_stage = str(getattr(p.stage, 'value', getattr(p.stage, 'name', p.stage)) or '')
            out.append((dep_id, p_state, p_stage))
        return out
    dep_states, err = _try(_dep_states)
    if err:
        errors.append(('Q4.1', err))
        errors.append(('Q4.3', err))
    dep_states = dep_states or []

    def _subtasks():
        if db is None:
            raise RuntimeError('db unavailable')
        return list(db.exec(select(Subtask).where(Subtask.task_id == getattr(t, 'id', ''))).all())
    subs, err = _try(_subtasks)
    if err:
        errors.append(('Q4.4', err))
    subs = subs or []

    def _completion_issues():
        from mio_taskhub.completion_gate import GateError, check_done
        try:
            return check_done(db, t)
        except GateError as e:
            # check_done 在 MIO_COMPLETION_GATE=block 时会抛；提取 issues 继续判定
            return [{'code': e.code, 'message': e.message}]

    issues, err = _try(_completion_issues)
    if err:
        errors.append(('Q5.2', err))
    # gate.completion_missing 在审批阶段是预期状态（任务还没 completion run），不算 blocking issue
    issues = [i for i in (issues or [])
              if isinstance(i, dict) and str(i.get('code') or '') not in ('gate.completion_missing',)]

    def _blocker_issues():
        from mio_taskhub.api.blockers import collect_blockers
        return [i for i in collect_blockers(db, t) if str(i.get('severity') or '') == 'blocking']

    blockers, err = _try(_blocker_issues)
    if err:
        errors.append(('Q5.2', err))
    # doc_gate 是当前正在推进的文档状态本身，审批前必然未完成；
    # 把它算进 Q5.2 会让「批准文档」这件事永远自我循环阻断（Q3.2/文档门已覆盖）。
    blockers = [b for b in (blockers or [])
                if str(b.get('kind') or '') != 'doc_gate']

    def _paths_ok():
        from mio_taskhub.completion_gate import resolve_task_path
        paths = list((getattr(t, 'doc_paths', None) or {}).values())
        paths += [str(x) for x in (getattr(t, 'deliverables', None) or [])]
        bad = []
        for rel in paths:
            p = resolve_task_path(t, str(rel))
            if p is None or not p.exists():
                bad.append(str(rel))
        return bad
    bad_paths, err = _try(_paths_ok)
    if err:
        errors.append(('Q5.4', err))
    bad_paths = bad_paths if bad_paths is not None else ['<checker_error>']

    # Q7.1/Q7.2 的健康探针：build_readiness 是 readiness 面板的机器检查器。
    # 它在 readiness.py 的旧 except 分支曾「异常即 ready=True」，这里反向要求它必须跑成功。
    def _build_readiness():
        from mio_taskhub.completion_gate import build_readiness
        return build_readiness(db, t)

    readiness, err = _try(_build_readiness)
    if err:
        errors.append(('Q7.1', err))
        errors.append(('Q7.2', err))

    from mio_taskhub.read_evidence import file_fingerprint, required_read_kinds, resolve_doc_path

    required_reads, err = _try(lambda: required_read_kinds(t))
    if err:
        errors.append(('Q6.1', err))
    required_reads = required_reads or []

    def _read_evidence_ok():
        """读证指纹与当前文档一致：优先 ReadEvidence，回退 doc_statuses.content_sha。

        同时接受两种指纹口径：record_read 写的是原始字节 sha256（file_fingerprint），
        _commit_status 写的是文本模式 sha256（compute_sha，Windows 下 CRLF 会被归一）。
        两种都算「当前指纹」，避免平台换行差异造成误判。
        """
        from sqlmodel import select

        from mio_taskhub.api.task_documents import _doc_content_of

        bad = []
        st = getattr(t, 'doc_statuses', None) or {}
        for k in required_reads:
            raw_fp = file_fingerprint(resolve_doc_path(t, k))
            try:
                text_sha = compute_sha(_doc_content_of(t, k))
            except Exception:  # noqa: BLE001
                text_sha = None
            text_fp = f'sha256:{text_sha}' if text_sha else ''
            if not raw_fp and not text_fp:
                bad.append(f'{k}:文件指纹为空')
                continue
            ev = None
            if db is not None:
                ev = db.exec(select(ReadEvidence)
                             .where(ReadEvidence.task_id == getattr(t, 'id', ''),
                                    ReadEvidence.document_kind == k)
                             .order_by(ReadEvidence.read_at.desc())).first()
            ds = st.get(k) if isinstance(st, dict) else None
            stored_sha = (ds or {}).get('content_sha') if isinstance(ds, dict) else None
            accepted = {x for x in (raw_fp, text_fp) if x}
            if stored_sha:
                accepted.add(str(stored_sha))
                accepted.add(f'sha256:{stored_sha}')
            if ev is not None:
                if str(ev.document_version or '') not in accepted:
                    bad.append(f'{k}:ReadEvidence.document_version 与当前指纹不一致')
                continue
            if not stored_sha or stored_sha not in (text_sha, raw_fp.removeprefix('sha256:')):
                bad.append(f'{k}:无读证且 doc_statuses.content_sha 缺失或不一致')
        return bad
    read_bad, err = _try(_read_evidence_ok)
    if err:
        errors.append(('Q6.3', err))
    read_bad = read_bad if read_bad is not None else ['<checker_error>']

    def _prepush_ok():
        """Q6.4 工程适配：只判服务端可判证据，reason 里写清判定范围。"""
        st = getattr(t, 'doc_statuses', None) or {}
        cur = st.get(kind) if isinstance(st, dict) else None
        stored_sha = (cur or {}).get('content_sha') if isinstance(cur, dict) else None
        bad: list[str] = []
        # sha 漂移时 gap_review.content_sha 会被 ensure_gap_review 刷成当前指纹，
        # 而 doc_statuses[kind].content_sha 仍是上次 commit 的旧值；二者任一绑定当前指纹
        # 即视为「指纹已校验」。漂移回落由 Q1/Q3 等重跑 + explicit UNCOVERED 负责，
        # 不应把可预期的文档改动升级成 HARD_FAIL。
        gr_sha = gr.get('content_sha')
        if not (gr_sha == current_sha or stored_sha == current_sha):
            bad.append(f'doc_statuses[{kind}].content_sha={stored_sha!r}、'
                       f'gap_review.content_sha={gr_sha!r} 均未绑定当前指纹={current_sha!r}')
        if _env_flag('MIO_DOC_GATE_ALLOW_NO_HUB') or _env_flag('MIO_ALLOW_FORCED_DOC'):
            bad.append('已开启 MIO_DOC_GATE_ALLOW_NO_HUB / MIO_ALLOW_FORCED_DOC 逃生舱')
        tid = str(getattr(t, 'id', '') or '')
        m = re.fullmatch(r'task-([0-9a-f]{8})', tid)
        expected = f'task-{m.group(1)}' if m else f'task-{tid[:8]}'
        branch = _git_branch(str(getattr(t, 'workspace', '') or ''))
        if branch is not None and branch != expected:
            bad.append(f'当前分支 {branch!r} 非 {expected!r}，pre-push 不校验')
        return bad, expected, branch
    prepush, prepush_err = _try(_prepush_ok)
    if prepush_err:
        errors.append(('Q6.4', prepush_err))
        prepush = ([f'<checker_error>: {prepush_err}'], 'task-????????', None)

    # ── 空集单列判定（Q7.3）──────────────────────────────────────────────
    empties: list[str] = []
    if trace is not None and int(trace.get('fr_total') or 0) == 0:
        empties.append('fr_total==0')
    if not required_reads:
        empties.append('required_reads==[]')
    if not docs:
        empties.append('docs==[]')
    if not req_table:
        empties.append('D表空')

    # ── 组装 29 条 ───────────────────────────────────────────────────────
    items: dict[str, dict] = {}

    # Q1.1 / Q1.2 / Q1.4 / Q1.5（explicit）
    items['Q1.1'] = _default_item('Q1.1')
    items['Q1.2'] = _default_item('Q1.2')
    items['Q1.4'] = _default_item('Q1.4')
    items['Q1.5'] = _default_item('Q1.5')

    # Q1.3（hard）
    if trace is None:
        items['Q1.3'] = _hard('Q1.3', False, None, 'traceability 检查器异常（fail-closed）', error=True)
    elif int(trace.get('fr_total') or 0) == 0:
        items['Q1.3'] = _hard('Q1.3', False, json.dumps(trace, ensure_ascii=False),
                             'fr_total==0：空集独立 FAIL，不能并入通过')
    elif trace.get('fr_uncovered'):
        items['Q1.3'] = _hard('Q1.3', False, json.dumps(trace, ensure_ascii=False),
                             f"fr_uncovered={trace['fr_uncovered']}")
    else:
        items['Q1.3'] = _hard('Q1.3', True, json.dumps(trace, ensure_ascii=False),
                             f"fr_total={trace.get('fr_total')}，fr_uncovered=[]")

    # Q2.1（hard）
    if req_table is None or not isinstance(req_table, dict):
        items['Q2.1'] = _hard('Q2.1', False, None, 'decision_table 检查器异常（fail-closed）', error=True)
    elif not req_table:
        items['Q2.1'] = _hard('Q2.1', False, 'requirement D 表为空',
                             '无 D 表 → checked=False → FAIL（事实冲突，不可 force）')
    else:
        items['Q2.1'] = _hard('Q2.1', True,
                             f'D 表 {len(req_table)} 行：{", ".join(sorted(req_table)[:8])}',
                             'requirement 为权威源且 rows>0')

    # Q2.2（hard）
    if open_decs is None:
        items['Q2.2'] = _hard('Q2.2', False, None, 'Decision 表查询异常（fail-closed）', error=True)
    elif open_decs:
        q = '; '.join(str(getattr(d, 'question', '') or '')[:60] for d in open_decs[:5])
        items['Q2.2'] = _hard('Q2.2', False, f'open_decisions={len(open_decs)}: {q}',
                             '存在 open 决策挂在该任务，内容未定稿')
    else:
        items['Q2.2'] = _hard('Q2.2', True, 'open_decisions=0', '无 open 决策')

    # Q2.3（explicit）
    items['Q2.3'] = _default_item('Q2.3')

    # Q2.4（hard）
    if consistency is None or not consistency.get('checked'):
        items['Q2.4'] = _hard('Q2.4', False, json.dumps(consistency or {}, ensure_ascii=False),
                             'check_decision_consistency.checked=False：静默跳过视为未覆盖 → FAIL（事实冲突）')
    elif consistency.get('errors'):
        items['Q2.4'] = _hard('Q2.4', False,
                             json.dumps(consistency.get('errors'), ensure_ascii=False),
                             '跨文档 D 编号冲突：force=true 也不放行')
    else:
        items['Q2.4'] = _hard('Q2.4', True, 'checked=True, errors=[]', 'D 编号跨文档一致')

    # Q3.1（hard）
    if discs is None:
        items['Q3.1'] = _hard('Q3.1', False, None, 'Discussion 表查询异常（fail-closed）', error=True)
    elif not discs:
        items['Q3.1'] = _hard('Q3.1', False, 'discussions=0',
                             '零条讨论 → FAIL（「有一条就算」已作废）')
    else:
        bad_disc = [str(getattr(d, 'id', '') or '') for d in discs
                    if str(getattr(d, 'status', '') or '').lower() != 'closed'
                    or not (str(getattr(d, 'conclusions', '') or '').strip()
                            or str(getattr(d, 'conclusion', '') or '').strip())]
        if bad_disc:
            items['Q3.1'] = _hard('Q3.1', False, f'未闭环讨论={bad_disc[:5]}',
                                  'discussions 须全部 status=closed 且结论非空')
        else:
            items['Q3.1'] = _hard('Q3.1', True, f'discussions={len(discs)} 全部 closed 且有结论',
                                  '讨论已闭环')

    # Q3.2（hard）
    items['Q3.2'] = _hard('Q3.2', stage_ok, stage_reason, stage_reason)

    # Q3.3 / Q3.4（explicit）
    items['Q3.3'] = _default_item('Q3.3')
    items['Q3.4'] = _default_item('Q3.4')

    # Q4.1（hard）
    if deps is None or dep_states is None:
        items['Q4.1'] = _hard('Q4.1', False, None, 'dependency 检查器异常（fail-closed）', error=True)
    else:
        bad_deps: list[str] = []
        if db is not None:
            for did in deps:
                p = db.get(Task, did) if isinstance(did, str) else None
                if p is None or not dependency_satisfied(p):
                    bad_deps.append(str(did))
        else:
            bad_deps = [f'{did}:{state}/{stage}' for did, state, stage in dep_states
                        if state not in ('completed',) and stage not in ('done',)]
        if bad_deps:
            items['Q4.1'] = _hard('Q4.1', False, f'未满足依赖={bad_deps}',
                                  'all(dependency_satisfied(dep)) 不成立')
        else:
            items['Q4.1'] = _hard('Q4.1', True, f'deps={len(deps)} 全部满足', '依赖均已满足')

    # Q4.2（hard）
    if dep_json_err:
        items['Q4.2'] = _hard('Q4.2', False, dep_json_err,
                             'depends_on JSON 解析失败 → ERROR → FAIL，不静默置空', error=True)
    else:
        items['Q4.2'] = _hard('Q4.2', True, f'depends_on={getattr(t, "depends_on", None)!r}',
                             '依赖 JSON 可解析')

    # Q4.3（hard）
    if dep_states is None:
        items['Q4.3'] = _hard('Q4.3', False, None, '依赖复查检查器异常（fail-closed）', error=True)
    else:
        dead = [f'{did}:{state}/{stage}' for did, state, stage in dep_states
                if state in ('cancelled', 'failed') or stage == 'cancelled'
                or state == 'missing' or state == 'invalid']
        if dead:
            items['Q4.3'] = _hard('Q4.3', False, f'死亡依赖={dead}',
                                  '审批关卡复查发现前置 cancelled/failed/dead → FAIL')
        else:
            items['Q4.3'] = _hard('Q4.3', True, f'复查 {len(dep_states)} 条依赖均存活',
                                  'ready 后依赖已重新校验')

    # Q4.4（hard）
    if subs is None:
        items['Q4.4'] = _hard('Q4.4', False, None, 'Subtask 表查询异常（fail-closed）', error=True)
    else:
        blocked = [str(getattr(s, 'title', '') or '')[:40] for s in subs
                   if str(getattr(s.status, 'value', getattr(s.status, 'name', s.status)) or '') == SubtaskStatus.BLOCKED.value]
        if blocked:
            items['Q4.4'] = _hard('Q4.4', False, f'blocked_subtasks={blocked}',
                                  '存在标「阻塞」的子任务，未清零')
        else:
            items['Q4.4'] = _hard('Q4.4', True, f'subtasks={len(subs)}，blocked=0', '无阻塞子任务')

    # Q5.1（explicit）
    items['Q5.1'] = _default_item('Q5.1')

    # Q5.2（hard）
    if issues is None and blockers is None:
        items['Q5.2'] = _hard('Q5.2', False, None, 'completion_gate/blockers 检查器异常（fail-closed）', error=True)
    else:
        all_issues = [str(i.get('code') or i.get('kind') or '') for i in (issues or [])]
        all_issues += [str(b.get('kind') or '') for b in (blockers or [])]
        all_issues = [x for x in all_issues if x]
        if all_issues:
            items['Q5.2'] = _hard('Q5.2', False, json.dumps(all_issues[:10], ensure_ascii=False),
                                  '存在 blocking 级 issue/blocker；completion_gate 默认 warn 在审批关卡升为 block')
        else:
            items['Q5.2'] = _hard('Q5.2', True, 'issues=0, blockers=0', '无 blocking 级问题')

    # Q5.3（hard）：forced/waiver 三项留痕
    forced_bad: list[str] = []
    if gr.get('forced') and not all(gr.get(f) for f in ('forced_by', 'forced_at', 'forced_reason')):
        forced_bad.append('gap_review.forced 缺 by/at/reason')
    if isinstance(statuses, dict):
        for k, v in statuses.items():
            if not isinstance(v, dict) or not v.get('forced'):
                continue
            g = v.get('gap_review') if isinstance(v.get('gap_review'), dict) else {}
            if not all(g.get(f) for f in ('forced_by', 'forced_at', 'forced_reason')):
                forced_bad.append(f'doc_statuses[{k}].forced 缺 by/at/reason')
    if forced_bad:
        items['Q5.3'] = _hard('Q5.3', False, json.dumps(forced_bad, ensure_ascii=False),
                              '所有豁免须带 by/at/reason 三项留痕')
    else:
        items['Q5.3'] = _hard('Q5.3', True, '无裸奔豁免', '豁免均有留痕')

    # Q5.4（hard）
    if bad_paths is None:
        items['Q5.4'] = _hard('Q5.4', False, None, '路径解析检查器异常（fail-closed）', error=True)
    elif bad_paths:
        items['Q5.4'] = _hard('Q5.4', False, json.dumps(bad_paths[:10], ensure_ascii=False),
                              'doc_paths / deliverables 存在不可解析或不存在的文件')
    else:
        items['Q5.4'] = _hard('Q5.4', True, 'paths 全部可解析且文件存在', '路径检查通过')

    # Q6.1（hard）
    if required_reads is None:
        items['Q6.1'] = _hard('Q6.1', False, None, 'required_read_kinds 检查器异常（fail-closed）', error=True)
    elif not required_reads:
        items['Q6.1'] = _hard('Q6.1', False, 'required_reads=[]',
                              'required_reads 空集独立 FAIL，不得沿用 passed=True')
    else:
        items['Q6.1'] = _hard('Q6.1', True, f'required_reads={required_reads}', '非空声明')

    # Q6.2（explicit）
    items['Q6.2'] = _default_item('Q6.2')

    # Q6.3（hard）
    if read_bad is None:
        items['Q6.3'] = _hard('Q6.3', False, None, '读证检查器异常（fail-closed）', error=True)
    elif read_bad:
        items['Q6.3'] = _hard('Q6.3', False, json.dumps(read_bad[:8], ensure_ascii=False),
                              '读证 content_sha 指纹与当前文档不一致')
    else:
        items['Q6.3'] = _hard('Q6.3', True, f'required_reads={len(required_reads)} 指纹一致',
                              '读证指纹与当前文档一致')

    # Q6.4（hard，服务端可判部分）
    if prepush_err is not None:
        items['Q6.4'] = _hard('Q6.4', False, prepush_err,
                              'pre-push 可判证据检查器异常（fail-closed）', error=True)
    else:
        prepush_bad, expected_branch, actual_branch = prepush
        if prepush_bad:
            items['Q6.4'] = _hard(
                'Q6.4', False,
                json.dumps(prepush_bad, ensure_ascii=False),
                '服务端仅能判定这些可判证据：doc_statuses/gap_review.content_sha 是否绑定当前指纹、'
                '逃生舱开关、workspace 可读 git 仓库时当前分支是否为 task-<id>'
                '（本地 hook 运行记录服务端不可读）'
                + (f'；hint：非 {expected_branch} 分支，pre-push 不校验' if any('分支' in x for x in prepush_bad) else ''),
            )
        else:
            items['Q6.4'] = _hard(
                'Q6.4', True,
                f'content_sha 绑定一致；分支={actual_branch or "非git仓库/不可读"}',
                '服务端仅能判定这些可判证据：doc_statuses.content_sha、逃生舱开关、'
                'workspace 可读 git 仓库时当前分支是否为 task-<id>（本地 hook 运行记录服务端不可读）',
            )

    # Q7.1 / Q7.2（hard）：前序检查器执行状态
    if errors:
        detail = '; '.join(f'{q}:{e}' for q, e in errors[:8])
        items['Q7.1'] = _hard('Q7.1', False, detail,
                              '有检查器异常 → ERROR 视同 FAIL（ran and not error 不成立）', error=True)
        items['Q7.2'] = _hard('Q7.2', False, detail,
                              '异常 fail-closed 已生效：ERROR → FAIL，对齐 claim.py:154', error=True)
    else:
        items['Q7.1'] = _hard('Q7.1', True, f'{len(QIDS) - 3} 个检查器全部执行成功', '每个检查器 ran and not error')
        items['Q7.2'] = _hard('Q7.2', True, 'except → ERROR → FAIL 已启用',
                              '异常一律 fail-closed，对齐 claim.py:154 的 return False')

    # Q7.3（hard）：空集单列
    if empties:
        items['Q7.3'] = _hard('Q7.3', False, json.dumps(empties, ensure_ascii=False),
                              '空集各自独立 FAIL，不得并入通过（' + '、'.join(empties) + '）')
    else:
        items['Q7.3'] = _hard('Q7.3', True, '无空集', 'fr_total / required_reads / docs / D 表均非空')

    # Q7.4（hint）：不参与 verdict
    items['Q7.4'] = _mk('Q7.4', 'N/A', 'N/A', None,
                        '仅提示：检查器健康面板每项 executed/result/timestamp 是否可见')

    # ── explicit 项：读载体三态 + 四项证据 + 自审自批策略 ─────────────────
    deny_self = (os.environ.get('MIO_GAP_SELF_REVIEW') or 'allow').strip().lower() == 'deny'
    actor = _current_actor or gr.get('reviewer')
    for qid in EXPLICIT_QIDS:
        st = stored.get(qid) if isinstance(stored, dict) else None
        st = st if isinstance(st, dict) else {}
        out = items[qid]
        state = str(st.get('state') or 'UNCOVERED')
        evidence = st.get('evidence')
        reason = None
        if state == 'CONFIRMED_CLEAN':
            missing = [f for f in ('by', 'at', 'bound_sha', 'scope') if not st.get(f)]
            if missing:
                state = 'UNCOVERED'
                reason = '四项证据不齐，缺 ' + ', '.join(missing)
            elif current_sha is not None and st.get('bound_sha') != current_sha:
                state = 'UNCOVERED'
                reason = 'bound_sha 与当前文档指纹不一致'
            elif deny_self and actor and st.get('by') and str(st.get('by')) == str(actor):
                note = (f'SELF_REVIEW_DENIED: by={st.get("by")} == actor={actor}'
                        '（MIO_GAP_SELF_REVIEW=deny，该确认不计入有效证据）')
                evidence = f'{evidence} | {note}' if evidence else note
                reason = note
                state = 'UNCOVERED'
                out['self_review_denied'] = True
        elif state == 'OBJECTED':
            reason = '存在异议，须关闭异议后方可确认'
        out['state'] = state
        out['kind'] = 'explicit'
        out['machine_result'] = 'N/A'
        out['evidence'] = evidence
        out['reason'] = reason
        # 四项证据随 item 一起回传；sha 漂移/自审拒绝时留 None，便于 snapshot 直接渲染。
        for f in ('by', 'at', 'bound_sha', 'scope', 'objection'):
            out[f] = st.get(f)

    return items


# ── verdict / force ──────────────────────────────────────────────────────
def derive_verdict(items: dict[str, dict]) -> str:
    """CLEARED 当且仅当：hard 全 PASS + explicit 全 CONFIRMED_CLEAN + 无任何 OBJECTED。

    hint（Q7.4）永不参与。否则按优先级 HARD_FAIL > OBJECTED > UNCOVERED。
    """
    items = items or {}
    any_hard_bad = any(
        (items.get(q) or {}).get('machine_result') in ('FAIL', 'ERROR') for q in HARD_QIDS)
    any_objected = any(
        (it or {}).get('state') == 'OBJECTED' for it in items.values()
        if (it or {}).get('kind') in ('hard', 'explicit'))
    if any_hard_bad:
        return 'HARD_FAIL'
    if any_objected:
        return 'OBJECTED'
    hard_ok = all((items.get(q) or {}).get('machine_result') == 'PASS' for q in HARD_QIDS)
    explicit_ok = all(
        (items.get(q) or {}).get('state') == 'CONFIRMED_CLEAN'
        and not (items.get(q) or {}).get('self_review_denied')
        for q in EXPLICIT_QIDS)
    return 'CLEARED' if hard_ok and explicit_ok else 'UNCOVERED'


def force_allowed(verdict: str, items: dict[str, dict]) -> bool:
    """事实冲突 / 机器 FAIL 不可绕；仅 UNCOVERED/OBJECTED 可 force 放行。"""
    items = items or {}
    for qid in _NON_FORCEABLE_QIDS:
        if (items.get(qid) or {}).get('machine_result') in ('FAIL', 'ERROR'):
            return False
    for qid, it in items.items():
        if (it or {}).get('kind') == 'hard' and (it or {}).get('machine_result') in ('FAIL', 'ERROR'):
            return False
    return verdict in ('UNCOVERED', 'OBJECTED')


def gate_mode(task=None) -> str:
    """MIO_PREAPPROVAL_GAP_GATE=block|warn|off，默认 block。

    MIO_PREAPPROVAL_GAP_LEGACY=1 时仅存量任务（无 gap_review 或 doc_statuses 为空）
    降为 warn；新任务照常 block。
    """
    raw = (os.environ.get('MIO_PREAPPROVAL_GAP_GATE')
           or os.environ.get('MIO_APPROVAL_GAP_GATE') or 'block').strip().lower()
    mode = raw if raw in ('block', 'warn', 'off') else 'block'
    if mode == 'block' and _env_flag('MIO_PREAPPROVAL_GAP_LEGACY'):
        statuses = getattr(task, 'doc_statuses', None) if task is not None else None
        legacy = not isinstance(statuses, dict) or not statuses
        if not legacy:
            legacy = not any(
                isinstance(v, dict) and isinstance(v.get('gap_review'), dict)
                for v in statuses.values())
        if legacy:
            return 'warn'
    return mode


def snapshot_payload(db, t, kind: str) -> dict:
    """GET snapshot 的响应体；不落库（落库由接入层写 ApprovalGapSnapshot）。"""
    docs = _all_doc_contents(t)
    current_sha = compute_sha(docs.get(kind))
    statuses = getattr(t, 'doc_statuses', None) or {}
    entry = statuses.get(kind) if isinstance(statuses, dict) else None
    gr = (entry or {}).get('gap_review') if isinstance(entry, dict) else None
    gr = gr if isinstance(gr, dict) else gap_review_default()
    items = run_checks(db, t, kind, current_sha, docs)
    verdict = derive_verdict(items)

    counts = {
        'total': len(QIDS), 'hard': len(HARD_QIDS), 'explicit': len(EXPLICIT_QIDS),
        'hint': len(HINT_QIDS),
        'passed': sum(1 for q in HARD_QIDS if (items.get(q) or {}).get('machine_result') == 'PASS'),
        'uncovered': sum(1 for it in items.values() if (it or {}).get('state') == 'UNCOVERED'),
        'objected': sum(1 for it in items.values() if (it or {}).get('state') == 'OBJECTED'),
        'failed': sum(1 for q in HARD_QIDS if (items.get(q) or {}).get('machine_result') in ('FAIL', 'ERROR')),
        'hint_only': len(HINT_QIDS),
    }
    out_items = [dict(qid=qid, title=QIDS[qid]['title'], **it) for qid, it in items.items()]
    return {
        'task_id': getattr(t, 'id', ''),
        'kind': kind,
        'content_sha': current_sha,
        'verdict': verdict,
        'checked_at': gr.get('checked_at') or _iso_now(),
        'counts': counts,
        'items': out_items,
        'force_allowed': force_allowed(verdict, items),
        'snapshot_id': str(uuid.uuid4()),
    }
