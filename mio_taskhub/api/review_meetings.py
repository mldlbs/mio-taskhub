"""研发评审会 REST 端点（任务 a20f3f9f，契约见 docs/taskhub/review-meeting/api.md §18）。

POST   /reviews/extract                      规则提取 + 落 review_point
GET    /reviews/points                       列表（status/kind/cluster 筛选 + 分页）
GET    /reviews/points/{point_id}             单点详情
PATCH  /reviews/points/{point_id}/shortlist   勾选/取消 shortlist
POST   /reviews/points/{point_id}/decide      六动作裁决
POST   /reviews/meetings/open                 创建 Discussion(mode=review) 会议容器
POST   /reviews/meetings/{id}/close           关会门控 + 五段 review + TaskReview
GET    /reviews/meetings/{id}/trace           全链回溯

设计要点（对齐契约）：
  - 写操作校验顺序固定 404 → 403（点已有 reviewer 且不同人） → 状态/422。
  - 422 人话化，带「你要做的是」。
  - 不改文档状态、不改任务 stage；关会只写 TaskReview / Discussion / Subtask。
  - 提取走 mio_taskhub.review.extract，不在此重复解析规则。
"""
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case
from sqlmodel import Session, col, select

from mio_taskhub.db import get_session
from mio_taskhub.doc_paths import doc_path_of
from mio_taskhub.doc_quality import check_content
from mio_taskhub.events import emit_event
from mio_taskhub.models import (
    Decision,
    Discussion,
    DiscussionMessage,
    ReviewPoint,
    Subtask,
    Task,
    TaskReview,
)
from mio_taskhub.review import (
    document_version,
    enhance_with_llm,
    extract_review_points,
    task8_of,
)


# FR-3：LLM enhancer 注入点。默认 None（无 LLM 配置 → 直接降级，不联网）。
# 部署方可在启动时 set_llm_enhancer(callable) 接入自己的代理；测试可 monkeypatch。
class _EnhancerSlot:
    fn: Callable[[list[dict], dict], dict | None] | None = None


_LLM_ENHANCER = _EnhancerSlot()
_LLM_TIMELIMIT_SEC = 8


def set_llm_enhancer(fn):
    """注册 LLM enhancer：callable(points:list[dict], ctx:dict) -> dict|None。"""
    _LLM_ENHANCER.fn = fn


router = APIRouter(prefix="/reviews", tags=["reviews"])

EXTRACT_KINDS = ("requirement", "spec", "api", "decision")
# 默认只提取三类实质文档：decision 是裁决汇总（多为已裁决项），默认不进待拍板池。
EXTRACT_DEFAULT_KINDS = ("requirement", "spec", "api")
# 决策焦点模式：只保留带开放语义的决策点，章节陈述（section_gap）不进待拍板池。
DECISION_FOCUS = True
POINT_STATUSES = ("candidate", "shortlisted", "discussing", "resolved",
                  "rejected", "deferred")
POINT_KINDS = ("section_gap", "fr_contract", "api_contract", "data_rule",
               "risk_assumption", "decision_point", "premise", "nfr",
               "acceptance", "error_contract", "idempotency", "compat",
               "scope_boundary", "functional", "risk")
ACTIONS = ("confirm", "amend", "reject", "decide", "test", "defer")
TERMINAL = ("resolved", "rejected", "deferred")

# 写回决策章节的终态中文标签（前端/文档统一口径）
STATUS_LABEL = {'resolved': '采纳', 'rejected': '驳回', 'deferred': '暂缓'}
WRITE_BACK_HEADING = '评审决策记录'
_WRITE_BACK_SECTION_RE = re.compile(r'^## 评审决策记录[^\n]*\n.*?(?=^## |\Z)', re.M | re.S)

# ── 评审视角分级（FR-3 无 LLM 时的规则兜底）──────────────────────────────
# 问题：extract 只做"文档切片"，307 条里 high=0、why/suggestion 全空，
#       人打开面板看到的是表格行原文，没法判断该评哪条。
# 约定：规则只生成 why/risk/suggestion，**不删点、不改 claim**，
#       因此 H5 盲回放的召回口径（44%）与去重指纹完全不受影响。
# 风险语义复用 HIGH_KW / MED_KW 的分级，但增加"评审价值"判定：
# 数值阈值、待定表述、强约束、契约冲突优先；纯 FR 表格行 / 章节标题降级。
_REVIEW_RULES = (
    # 只匹配"待拍板"语义，不匹配"结构化建议"这类描述性名词（避免误判）
    (r'待确认|待定|暂定|TBD|未定|由.{0,10}决定|自行决定|建议(?:采用|使用|用|改为|增加|将)|应该(?:采用|使用|用|由)', 'high',
     '存在未决表述（{m}），口径未锁定，评审需定责人与结论。',
     '明确该点的最终口径、决策人与完成时间，回填文档。'),
    # 只匹配"限制/阈值"语义：上限/下限/不超过/至少 + 数字，或百分比/时长。
    # 不匹配"追加 1 条记录""15 个字段"这类普通计数（避免噪声灌入高风险）。
    (r'(?:阈值|上限|下限|不超过|至少|最多|最少|超过|大于等于|小于等于)\s*\d|\b\d+(?:\.\d+)?\s*(?:%|ms|秒|分钟|小时)\b', 'high',
     '阈值或限制（{m}）缺确定依据，评审需核来源与边界。',
     '确认数值来源、测试依据、超界处理，回填文档。'),
    (r'必须|禁止|不得|只能|仅支持|不支持|不允许|强制|无权', 'medium',
     '强约束（{m}）缺例外场景说明，评审需确认兼容与边界。',
     '补例外场景、兼容性说明与失败处理。'),
    (r'错误码|\b[45]\d{2}\b|幂等|重试|超时|并发|兼容|回退|降级', 'medium',
     '接口/运行契约（{m}）需从调用方视角确认一致性。',
     '对齐调用方与实现方契约，补错误码与幂等测试。'),
)
_LOW_ROW = re.compile(r'^\s*(?:FR|AC|NFR|TC)\s*[-–]\s*\d+\s*/', re.I)


def _review_judgement(p: dict) -> tuple[str, str, str]:
    """给文档切片补评审视角，返回 (why_it_matters, risk_level, suggested_action)。"""
    text = '%s %s' % (p.get('claim') or '', p.get('quote') or '')
    for pattern, risk, why_tpl, act_tpl in _REVIEW_RULES:
        m = re.search(pattern, text, re.I)
        if m:
            token = (m.group(0) or '')[:24]
            return why_tpl.format(m=token), risk, act_tpl.format(m=token)
    claim = str(p.get('claim') or '').strip()
    if _LOW_ROW.match(claim):
        return ('功能条目为规格陈述，通常不需逐条评审；仅当验收口径不清时升级。',
                'low', '确认验收口径是否清晰，不清晰则补验收用例。')
    if p.get('kind') == 'section_gap':
        return ('章节结构陈述，需确认是否隐含未写明的关键约束。', 'low',
                '对照需求确认该章节是否缺关键约束或边界。')
    return ('文档陈述需确认是否隐含未验证的假设。', 'low',
            '确认该陈述的依据，必要时补证据或转验收项。')


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat() if dt else None


def _err(status: int, msg: str) -> NoReturn:
    raise HTTPException(status_code=status, detail=msg)


def _task_or_404(task_id: str, db: Session) -> Task:
    t = db.get(Task, task_id)
    if not t:
        _err(404, f"任务 {task_id} 不存在。你要做的是：核对任务 ID 后重试")
    return t


def _doc_content(t: Task, kind: str) -> tuple[str, str, str]:
    """返回 (content, rel_path, doc_state)；文件不存在返回空正文。"""
    rel = doc_path_of(t, kind) or ''
    ws = (t.workspace or '').strip()
    p = Path(rel)
    if not p.is_absolute() and ws:
        p = Path(ws) / p
    content = ''
    if rel and p.is_file():
        try:
            content = p.read_text(encoding='utf-8', errors='replace')
        except OSError:
            content = ''
    state = (t.doc_statuses or {}).get(kind, {}).get('state', '') if isinstance(t.doc_statuses, dict) else ''
    return content, rel, state


def norm_key(text: str) -> str:
    """claim 归一化，用于同簇内判冲突（粗粒度：去标点空白）。"""
    return re.sub(r'[\s\W_]+', '', str(text or '')).lower()


def _cluster_id(dedup_key: str, seq_by_key: dict) -> str | None:
    """FR-5：同 task 内同 dedup_key（跨文档）归同一簇 C1/C2/...。"""
    if not dedup_key:
        return None
    if dedup_key not in seq_by_key:
        seq_by_key[dedup_key] = 'C%d' % (len(seq_by_key) + 1)
    return seq_by_key[dedup_key]


# 强制入会只针对「真正需要拍板」的点。risk=high 单条件已废弃：
# 章节陈述（section_gap）常被判 high，强制入会会把 600 条噪音推给用户。
# 现在要求：kind 属于决策焦点集合，且命中跨文档冲突 / 前提缺样本 / 未决语义。
_FORCE_KINDS = frozenset({
    'decision_point', 'nfr', 'risk_assumption', 'scope_boundary',
    'error_contract', 'idempotency', 'compat', 'premise', 'risk',
})
_UNSETTLED_RE = re.compile(
    r'待确认|待定|暂定|未定|无源|无数据源|未定稿|待用户|待补|暂缓|'
    r'待建立|待抽检|待核实|需.{0,4}确认|来源未|不处处成立|未抽样|'
    r'未核查|未率定|不可控|长期无源|冲突|是否'
)


def _force_shortlist(p: ReviewPoint, kind_conflicts: set) -> tuple[bool, str]:
    """FR-6 强制入会判定，返回 (是否强制, 原因)。

    条件（需先属于决策焦点 kind）：跨文档同簇冲突 / premise 无样本量 / 未决语义。
    risk=high 不再单独触发强制。
    """
    if p.kind not in _FORCE_KINDS:
        return False, ''
    if p.cluster_id and p.cluster_id in kind_conflicts:
        return True, '跨文档同簇冲突'
    if p.kind == 'premise' and not re.search(r'样本|样本量|sample|n\s*=', p.claim + p.quote, re.I):
        return True, '前提缺样本量说明'
    if _UNSETTLED_RE.search('%s %s' % (p.claim or '', p.quote or '')):
        return True, '未决语义待拍板'
    return False, ''


def _apply_shortlist(points: list, existing: dict) -> dict:
    """FR-6：强制入会 + 每 kind ≥1 + 总数 5-10，返回 {point_id: reason}。

    已有状态（candidate/shortlisted/discussing/终态）一律尊重，不回退。
    """
    selected = {}
    # 1. 强制入会
    for p in points:
        if p.status in TERMINAL:
            continue
        force, reason = _force_shortlist(p, existing.get('conflicts', set()))
        if force:
            selected[p.id] = reason
    # 2. 每个出现的 kind 至少 1 点（候选按 risk 降序挑）
    by_kind = {}
    for p in points:
        if p.status in TERMINAL:
            continue
        by_kind.setdefault(p.kind, []).append(p)
    for k, group in by_kind.items():
        if not any(p.id in selected for p in group):
            top = sorted(group, key=lambda x: {'high': 0, 'medium': 1, 'low': 2}.get(x.risk_level, 3))[0]
            selected[top.id] = f'{k} 至少 1 点'
    # 3. 总数裁剪到 10（按 risk 降序保留，超出的不勾选但仍是 candidate 永久保留）
    if len(selected) > 10:
        order = {'high': 0, 'medium': 1, 'low': 2}
        ranked = sorted(selected, key=lambda pid: (
            order.get(next((p.risk_level for p in points if p.id == pid), 'low'), 3), pid))
        selected = {pid: selected[pid] for pid in ranked[:10]}
    return selected


# ── 人话 brief：把文档切片翻译成「待拍板卡片」─────────────────────────────
# 只做呈现层转换，不改 claim/quote/risk，也不落新 DB 列（随序列化返回）。
_ASK_BY_KIND = {
    'nfr': '这条指标要不要作为验收标准？',
    'decision_point': '这件事现在定还是延后？',
    'error_contract': '这个错误码口径和调用方对齐了吗？',
    'fr_contract': '这条 FR 契约要不要按当前口径定稿？',
    'acceptance': '这条验收条件要不要纳入验收清单？',
    'api_contract': '这个接口约定要不要按当前定义定稿？',
    'functional': '这个接口行为要不要按当前定义定稿？',
    'data_rule': '这条数据规则要不要按当前口径落地？',
    'idempotency': '这个幂等/重试口径要不要按当前方案定稿？',
    'compat': '这个兼容性口径要不要按当前方案确认？',
    'scope_boundary': '这条范围边界要不要按当前定义确认？',
    'risk_assumption': '这个假设/风险要不要现在处理？',
    'premise': '这个前提要不要补证据后确认？',
    'section_gap': '这条章节缺口要不要现在补齐口径？',
    'risk': '这条风险要不要现在定处理方式？',
}
_RISK_BY_KIND = {
    'nfr': '不定则验收无依据，上线后指标争议无法收口',
    'decision_point': '不定则实现方与调用方各自理解，返工成本更高',
    'error_contract': '口径不对齐会让调用方按错误码走错分支',
    'acceptance': '不定则验收用例无法写，交付标准模糊',
    'api_contract': '不定则接口实现与调用约定容易脱节',
    'fr_contract': '不定则需求的边界与例外场景没人认账',
    'data_rule': '不定则数据存储与字段口径会分叉',
    'idempotency': '不定则重试与幂等实现会出现重复副作用',
    'compat': '不定则兼容旧版本时容易踩坑',
    'scope_boundary': '不定则做多做少都由实现方猜',
    'premise': '不定则前提一旦不成立，结论会整体失效',
    'risk_assumption': '不定则风险暴露时没人知道该找谁',
    'section_gap': '不定则文档缺口会被带进实现',
    'risk': '不定则风险没有处理责任人',
}


def _brief_topic(p: ReviewPoint) -> str:
    """从 claim/quote 抽一个具体实体，供 options/risk 拼可执行文案。"""
    text = '%s %s' % (p.claim or '', p.quote or '')
    m = re.search(
        r'(?:FR|NFR|AC|TC)\s*[-–]\s*\d+|\b[45]\d{2}\b|'
        r'\b\d+(?:\.\d+)?\s*(?:%|ms|s|秒|分钟|小时)\b|[A-Za-z][A-Za-z0-9_]{1,15}[-–]\d+',
        text, re.I)
    if m:
        topic = m.group(0).strip()
        # 同一行若有阈值/时长，一并拼进 topic，让选项可直接执行
        extra = re.search(r'\b\d+(?:\.\d+)?\s*(?:%|ms|s|秒|分钟|小时)\b', text)
        if extra and extra.group(0).strip() not in topic:
            topic = '%s %s' % (topic, extra.group(0).strip())
        return topic
    for src in ((p.claim or '').strip(), (p.quote or '').strip()):
        frag = re.split(r'[，,。；;：:|]', src)[0].strip()
        frag = frag[:16].strip(' -*/`')
        if frag:
            return frag
    return '该事项'


def _brief_evidence(p: ReviewPoint) -> str:
    """取 claim/quote 的逐字片段（排除表格分隔符），why 必须引用原文。"""
    src = (p.quote or '').strip() or (p.claim or '').strip()
    frag = re.split(r'[|]', src)[0].strip()
    frag = re.sub(r'\s+', ' ', frag)
    if not frag:
        frag = (p.claim or '').strip()[:48]
    if len(frag) > 48:
        frag = frag[:48] + '…'
    return frag or '原文片段'


def _ask_from_claim(p: ReviewPoint) -> str:
    """所有 kind 的事项列统一用 claim 原文命题，避免同类点/跨 kind 全显示同一句通用问句。"""
    src = re.sub(r'\s+', ' ', (p.claim or '').strip()).strip(' -*/`|')
    if not src:
        src = re.sub(r'\s+', ' ', (p.quote or '').strip()).strip(' -*/`|')
    return src or _ASK_BY_KIND.get(p.kind or '', '这条事项要不要现在拍板定稿？')


def _brief_options(p: ReviewPoint, topic: str) -> list:
    """选项必须能执行且带 claim 关键词，不给「采纳/修改/驳回」空壳。"""
    if p.kind == 'decision_point':
        return [
            {'label': f'现在就定「{topic}」', 'note': '本轮给出结论并写入原文档'},
            {'label': f'延后「{topic}」到下一轮', 'note': '本轮不定，明确下一轮时间与责任人'},
            {'label': f'指定责任人后再定「{topic}」', 'note': '先补依据，由责任人给出最终口径'},
        ]
    # 按 kind 给差异化选项：每类回答该类真正要定的问题，不用通用三选一套所有点。
    by_kind = {
        'error_contract': [
            {'label': f'与调用方对齐「{topic}」后定稿', 'note': '确认调用方错误分支按此口径实现'},
            {'label': f'调整「{topic}」口径再定稿', 'note': '修改错误码/处理方式并同步调用方'},
            {'label': f'暂缓「{topic}」', 'note': '本轮不定，待联调确认后再拍板'},
        ],
        'nfr': [
            {'label': f'采纳「{topic}」并设为验收门槛', 'note': '确认规模/时延口径后写入测试通过线'},
            {'label': f'按现网量级重定「{topic}」', 'note': '先核对现网规模，再改指标与验收数字'},
            {'label': f'暂不设「{topic}」门槛', 'note': '仅记录耗时/指标，不作为通过失败条件'},
        ],
        'risk_assumption': [
            {'label': f'确认「{topic}」并指定处理人', 'note': '明确口径、责任人与完成时间，回填文档'},
            {'label': f'降级「{topic}」为已知风险', 'note': '本期不处理，记录在风险表并标注影响'},
            {'label': f'暂缓「{topic}」', 'note': '本轮不定，待数据/上游确认后再拍板'},
        ],
        'scope_boundary': [
            {'label': f'按当前边界定稿「{topic}」', 'note': '采纳文档现有范围，写入验收'},
            {'label': f'收窄/扩展「{topic}」边界', 'note': '明确本期做与不做，更新范围与非目标'},
            {'label': f'暂缓「{topic}」边界', 'note': '本轮不定，留待下一轮确认'},
        ],
        'decision_point': [
            {'label': f'现在就定「{topic}」', 'note': '本轮给出结论并写入原文档'},
            {'label': f'延后「{topic}」到下一轮', 'note': '本轮不定，明确下一轮时间与责任人'},
            {'label': f'指定责任人后再定「{topic}」', 'note': '先补依据，由责任人给出最终口径'},
        ],
    }
    if p.kind in by_kind:
        return by_kind[p.kind]
    return [
        {'label': f'按当前口径定稿「{topic}」', 'note': '采纳文档现有写法，直接写入验收/契约'},
        {'label': f'补充边界后采纳「{topic}」', 'note': f'先明确{topic}的边界或依据，再定稿'},
        {'label': f'暂缓「{topic}」', 'note': '本轮不定，留待下一轮评审再拍板'},
    ]


def build_brief(p: ReviewPoint) -> dict:
    """把一条评审切片翻译成人话「待拍板卡片」（纯函数，无副作用）。"""
    topic = _brief_topic(p)
    kind = p.kind or ''
    ask = _ask_from_claim(p)
    risk = '%s：%s' % (topic, _RISK_BY_KIND.get(
        kind, '不定则后续实现口径不一致，返工成本上升'))
    evidence = _brief_evidence(p)
    why = '原文「%s」直接涉及%s，不拍板就没有统一口径。' % (evidence, topic)
    return {
        'ask': ask,
        'risk': risk,
        'options': _brief_options(p, topic),
        'why': why,
        'source': {
            'kind': p.source_kind or '', 'path': p.source_path or '',
            'anchor': p.anchor or '',
        },
    }


def _serialize_point(p: ReviewPoint) -> dict:
    return {
        'id': p.id,
        'task_id': p.task_id,
        'seq': p.seq,
        'meeting_id': p.meeting_id,
        'source_doc': {
            'kind': p.source_kind, 'path': p.source_path,
            'version': p.source_version, 'status': p.source_status,
        },
        'kind': p.kind,
        'section': p.section,
        'anchor': p.anchor,
        'claim': p.claim,
        'quote': p.quote,
        'brief': build_brief(p),
        'why_it_matters': p.why_it_matters,
        'risk_level': p.risk_level,
        'suggested_action': p.suggested_action,
        'status': p.status,
        'origin': p.origin,
        'dedup_key': p.dedup_key,
        'cluster_id': p.cluster_id,
        'reject_reason': p.reject_reason,
        'annotations': p.annotations or [],
        'reviewer': p.reviewer,
        'decision_id': p.decision_id,
        'decided_at': _iso(p.decided_at),
        'fr_refs': p.fr_refs or [],
        'tc_refs': p.tc_refs or [],
        'rule_version': p.rule_version,
        'created_at': _iso(p.created_at),
        'updated_at': _iso(p.updated_at),
    }


# ── 18.1 extract ──────────────────────────────────────────────────────────

def _backfill_existing(exists, p: dict, db: Session) -> int:
    """历史点回填：老版本只落原文切片，重跑时按新规则补齐评审视角。

    不删点、不改 claim（保住可追溯与 H5 口径）。返回是否补了字段（0/1）。
    """
    if (exists.why_it_matters or '').strip():
        return 0
    why, review_risk, action = _review_judgement(p)
    exists.why_it_matters = why
    exists.suggested_action = action
    if exists.risk_level != 'high':
        exists.risk_level = review_risk
    exists.updated_at = _now()
    db.add(exists)
    return 1


def _extract_kinds_and_gate(t: Task, body: dict) -> tuple[list, list]:
    """校验 kinds 参数并跑文档质量门，返回合法 kinds。"""
    kinds = body.get('kinds')
    if kinds is None:
        kinds = list(EXTRACT_DEFAULT_KINDS)
    if not isinstance(kinds, list) or not kinds:
        _err(422, 'kinds 必须是非空数组。你要做的是：传 ["requirement","spec","api","decision"] 的子集')
    for k in kinds:
        if k not in EXTRACT_KINDS:
            _err(422, f'kinds 含不支持类型「{k}」。你要做的是：只看 requirement/spec/api/decision 四类文档')

    # 质量门：注册文档 errors>0 或分数<80 → 409；未注册/空文档跳过并告警，不再整体拦截。
    # 理由：decision 等可选 kind 缺失不应阻断对已就绪文档的提取。
    skipped = []
    for k in list(kinds):
        content, _, _ = _doc_content(t, k)
        if not content.strip():
            skipped.append(k)
            continue
        q = check_content(k, content or None)
        if q and (q.get('errors') or q.get('score', 100) < 80):
            _err(409, f'文档 {k} 质量门未过（errors={len(q.get("errors") or [])}，'
                      f'score={q.get("score")}）。你要做的是：先修文档质量再提取')
    if skipped:
        # 全跳过 = 无文档可提取，直接报错；部分跳过 = 记录到事件，返回时带 warnings
        if len(skipped) == len(kinds):
            _err(422, '所选文档均未写入或不存在：%s。你要做的是：先写入至少一份文档再提取'
                 % ', '.join(skipped))
        kinds = [k for k in kinds if k not in skipped]
    return kinds, skipped


def _collect_candidates(t: Task, kinds: list, db: Session, decision_focus: bool = False,
                        include_curated: bool = False):
    """收集本批候选点，返回 (candidates, skipped, versions, rule_judged, cluster_claims)。"""
    # 全局 seq（跨文档连续，避免 RP-id 撞 (task_id,seq) 唯一约束）
    max_seq = db.exec(select(ReviewPoint.seq).where(ReviewPoint.task_id == t.id)
                      .order_by(col(ReviewPoint.seq).desc())).first() or 0
    tid = t.id or ""
    prefix = task8_of(tid)
    seq = max_seq
    # FR-5：同 task 内已有簇映射（重跑时保持 cluster_id 稳定）
    existing_rows = db.exec(select(ReviewPoint).where(ReviewPoint.task_id == t.id)).all()
    seq_by_key = {}
    for old in sorted(existing_rows, key=lambda x: x.seq):
        if old.dedup_key and old.dedup_key not in seq_by_key:
            seq_by_key[old.dedup_key] = old.cluster_id or _cluster_id(old.dedup_key, seq_by_key)
    # 跨文档同簇但 claim 冲突 → 强制入会判定用
    cluster_claims = {}
    for old in existing_rows:
        if old.cluster_id:
            cluster_claims.setdefault(old.cluster_id, set()).add(norm_key(old.claim))

    candidates, skipped, versions, rule_judged = [], 0, {}, 0
    for k in kinds:
        content, rel, state = _doc_content(t, k)
        if not content:
            continue
        ver = document_version(content)
        versions[k] = ver
        pts, _stats = extract_review_points(content, tid, kind=k,
                                            decision_focus=decision_focus,
                                            include_curated=include_curated)
        for p in pts:
            dkey = p['dedup_key']
            exists = db.exec(select(ReviewPoint).where(
                ReviewPoint.task_id == t.id,
                ReviewPoint.dedup_key == dkey,
                ReviewPoint.source_kind == k,
            )).first()
            if exists:
                skipped += 1
                rule_judged += _backfill_existing(exists, p, db)
                if exists.cluster_id:
                    cluster_claims.setdefault(exists.cluster_id, set()).add(norm_key(p['claim']))
                continue
            cid = _cluster_id(dkey, seq_by_key)
            if cid:
                cluster_claims.setdefault(cid, set()).add(norm_key(p['claim']))
            seq += 1
            p.update({
                'id': 'RP-%s-%02d' % (prefix, seq), 'seq': seq,
                'source_kind': k, 'source_path': rel, 'source_version': ver,
                'source_status': state, 'cluster_id': cid,
                'why_it_matters': '', 'suggested_action': '',
                'origin': p.get('origin') or 'rule', 'rule_version': 'v1',
            })
            candidates.append(p)
    return candidates, skipped, versions, rule_judged, cluster_claims


@router.post('/extract')
def extract_points(body: dict, db: Session = Depends(get_session)):
    task_id = str(body.get('task_id') or '').strip()
    if not task_id:
        _err(422, 'task_id 必填。你要做的是：传任务 ID，如 "a20f3f9f"')
    t = _task_or_404(task_id, db)
    kinds, skipped_kinds = _extract_kinds_and_gate(t, body)
    include_curated = bool(body.get('include_curated', False))
    candidates, skipped, versions, rule_judged, cluster_claims = _collect_candidates(
        t, kinds, db, decision_focus=bool(body.get('decision_focus', DECISION_FOCUS)),
        include_curated=include_curated)

    # FR-3：LLM 增强（默认无 enhancer → 直接降级；不增删点，删点指令被忽略）
    llm_applied, degraded = 0, None
    include_llm = bool(body.get('include_llm', False))
    if include_llm and candidates:
        raw = None
        enhancer = _LLM_ENHANCER.fn
        if enhancer:
            try:
                raw = enhancer(candidates, {'task_id': t.id, 'kinds': kinds})
            except Exception as e:
                degraded = 'error:%s' % type(e).__name__
        candidates, llm_applied, degraded = enhance_with_llm(
            candidates, lambda pts, ctx: raw, {'task_id': t.id}) if raw else (candidates, 0, degraded or 'no_enhancer')

    # 建 row：规则兜底补评审视角（LLM 没给理由时用），不覆盖 LLM 已有结论
    out_points = []
    for p in candidates:
        curated = p.get('origin') == 'curated'
        why, review_risk, action = _review_judgement(p)
        if not curated:
            if not (p.get('why_it_matters') or '').strip():
                rule_judged += 1
            why = (p.get('why_it_matters') or '').strip() or why
            action = (p.get('suggested_action') or '').strip() or action
        # extract 判 high 的保留（不降级），其余按评审视角重新分级
        base_risk = p.get('risk') or p.get('risk_level')
        risk = base_risk if curated else ('high' if base_risk == 'high' else review_risk)
        if curated:
            # 清单已是人工筛过的待评审项，评审视角直接说明来源，不用模板覆盖。
            why = '人工评审清单 %s / %s：%s' % (
                p.get('group') or '', p.get('source') or '', p.get('impact') or '')
            action = '评审会逐条裁决；当前默认：%s' % (p.get('status_text') or '—')
        row = ReviewPoint(
            id=p['id'], task_id=t.id, seq=p['seq'],
            source_kind=p['source_kind'], source_path=p['source_path'],
            source_version=p['source_version'], source_status=p['source_status'],
            kind=p['kind'], section=p['section'], anchor=p['anchor'],
            claim=p['claim'], quote=p['quote'],
            why_it_matters=why,
            risk_level=risk,
            suggested_action=action,
            status='candidate', origin=p.get('origin') or 'rule', dedup_key=p['dedup_key'],
            cluster_id=p.get('cluster_id'), rule_version='v1',
        )
        db.add(row)
        out_points.append(row)

    # FR-6：强制入会（cluster 冲突判定基于本批 + 历史）
    conflicts = {cid for cid, claims in cluster_claims.items() if len(claims) > 1}
    forced = _apply_shortlist(out_points, {'conflicts': conflicts})
    for row in out_points:
        if row.id in forced:
            row.status = 'shortlisted'

    emit_event(db, type='review_extracted', entity='task', entity_id=t.id,
               payload={'kinds': kinds, 'points': len(out_points),
                        'skipped': skipped, 'forced': len(forced),
                        'llm_applied': llm_applied, 'degraded': degraded,
                        'rule_judged': rule_judged})
    db.commit()
    return {
        'task_id': t.id,
        'version': next(iter(versions.values()), ''),
        'points': [_serialize_point(p) for p in out_points],
        'skipped': skipped,
        'forced': len(forced),
        'warnings': ['文档未写入或不存在，已跳过：%s' % k for k in skipped_kinds],
        'decision_focus': bool(body.get('decision_focus', DECISION_FOCUS)),
        'include_curated': include_curated,
        'curated': sum(1 for p in out_points if p.origin == 'curated'),
        'llm': {'applied': llm_applied, 'degraded': degraded},
    }


# ── 18.2 points list ──────────────────────────────────────────────────────

@router.get('/points')
def list_points(
    task_id: str = Query(...),
    status: str | None = None,
    cluster_id: str | None = None,
    kind: str | None = None,
    page: int = 1,
    size: int = 50,
    sort: str = 'risk_level',
    order: str = 'desc',
    db: Session = Depends(get_session),
):
    _task_or_404(task_id, db)
    if page < 1 or page > 1000 or size < 1 or size > 200:
        _err(422, '分页参数越界：page 须 1-1000，size 须 1-200。你要做的是：调小参数')
    if status and status not in POINT_STATUSES:
        _err(422, f'status 非法「{status}」。你要做的是：用 {"/".join(POINT_STATUSES)} 之一')
    if sort not in ('risk_level', 'seq', 'created_at'):
        _err(422, 'sort 须为 risk_level/seq/created_at。你要做的是：换合法排序字段')
    if order not in ('asc', 'desc'):
        _err(422, 'order 须为 asc/desc。你要做的是：换合法排序方向')

    q = select(ReviewPoint).where(ReviewPoint.task_id == task_id)
    if status:
        q = q.where(ReviewPoint.status == status)
    if cluster_id:
        q = q.where(ReviewPoint.cluster_id == cluster_id)
    if kind:
        q = q.where(ReviewPoint.kind == kind)
    total = len(db.exec(q).all())
    # 风险是 low/medium/high 字符串，直接 ORDER BY 会得到 low > high 的错序，
    # 用 CASE 映射成数值再排，保证 high 永远排在最前。
    risk_rank = case(
        (col(ReviewPoint.risk_level) == 'high', 0),
        (col(ReviewPoint.risk_level) == 'medium', 1),
        (col(ReviewPoint.risk_level) == 'low', 2),
        else_=3,
    )
    if sort == 'risk_level':
        # risk_rank 0=high、2=low，数值越小风险越高。
        # 默认 order=desc 在语义上要「高风险在前」，因此映射到 rank 的 ASC。
        sort_expr = risk_rank.asc() if order == 'desc' else risk_rank.desc()
    elif sort == 'seq':
        sort_col = col(ReviewPoint.seq)
        sort_expr = sort_col.asc() if order == 'asc' else sort_col.desc()
    else:
        sort_expr = (col(ReviewPoint.created_at).asc() if order == 'asc'
                     else col(ReviewPoint.created_at).desc())
    q = q.order_by(sort_expr).offset((page - 1) * size).limit(size)
    return {'total': total, 'page': page, 'size': size,
            'items': [_serialize_point(p) for p in db.exec(q).all()]}


# ── 18.3 point detail ─────────────────────────────────────────────────────

@router.get('/points/{point_id}')
def get_point(point_id: str, db: Session = Depends(get_session)):
    p = db.get(ReviewPoint, point_id)
    if not p:
        _err(404, f'评审点 {point_id} 不存在。你要做的是：核对 RP-id 后重试')
    return _serialize_point(p)


def _point_or_404(point_id: str, db: Session) -> ReviewPoint:
    p = db.get(ReviewPoint, point_id)
    if not p:
        _err(404, f'评审点 {point_id} 不存在。你要做的是：核对 RP-id 后重试')
    return p


def _check_reviewer(p: ReviewPoint, actor: str):
    """轻量所有权：点已有 reviewer 且不同人 → 403（本机信任域无强鉴权）。"""
    if p.reviewer and actor and p.reviewer != actor:
        _err(403, f'评审点 {p.id} 由 {p.reviewer} 主审，{actor} 无权改。你要做的是：换回主审操作')


# ── 18.4 shortlist ────────────────────────────────────────────────────────

@router.patch('/points/{point_id}/shortlist')
def set_shortlist(point_id: str, body: dict, db: Session = Depends(get_session)):
    p = _point_or_404(point_id, db)
    _check_reviewer(p, str(body.get('actor') or ''))
    if p.status in TERMINAL:
        _err(409, f'评审点已终态（status={p.status}）。你要做的是：查 GET 确认历史，勿重复操作')
    if 'selected' not in body or not isinstance(body['selected'], bool):
        _err(422, 'selected 必填且须为布尔值。你要做的是：传 {"selected":true} 或 {"selected":false}')
    p.status = 'shortlisted' if body['selected'] else 'candidate'
    p.updated_at = _now()
    db.add(p)
    emit_event(db, type='review_shortlist', entity='review_point', entity_id=p.id,
               payload={'status': p.status})
    db.commit()
    return {'id': p.id, 'status': p.status}


# ── 18.5 decide ───────────────────────────────────────────────────────────

@router.post('/points/{point_id}/decide')
def decide_point(point_id: str, body: dict, db: Session = Depends(get_session)):
    p = _point_or_404(point_id, db)
    reviewer = str(body.get('reviewer') or body.get('actor') or 'user')
    _check_reviewer(p, reviewer)
    action = str(body.get('action') or '')
    if action not in ACTIONS:
        _err(422, f'action 须为 {"/".join(ACTIONS)} 之一。你要做的是：传合法动作')

    # 终态点补建 Decision：仅 action=decide 且尚未关联 Decision 时允许。
    # 只创建实体 + 回填 decision_id，不改状态/批注/reviewer/decided_at（审计只增不改）。
    backfill = p.status in TERMINAL and action == 'decide' and not p.decision_id
    if p.status in TERMINAL and not backfill:
        _err(409, f'评审点已终态（status={p.status}）。你要做的是：查 GET 确认历史，勿重复裁决')
    if p.status not in TERMINAL and p.status not in ('candidate', 'shortlisted', 'discussing'):
        _err(409, f'评审点当前不可裁决（status={p.status}）。你要做的是：确认该点仍在候选/入会状态')

    rationale = str(body.get('rationale') or '').strip()
    if action in ('reject', 'defer') and len(rationale) < 8:
        _err(422, f'{action} 必须填 ≥8 字理由（当前 {len(rationale)} 字）。你要做的是：说明为什么驳回/暂缓')

    if not backfill:
        status_map = {'confirm': 'resolved', 'amend': 'resolved', 'reject': 'rejected',
                      'decide': 'resolved', 'test': 'resolved', 'defer': 'deferred'}
        p.status = status_map[action]
        p.reviewer = reviewer
        p.decided_at = _now()
        p.updated_at = _now()
        if action in ('reject', 'defer'):
            p.reject_reason = rationale
        # rationale 即评审人批注原话，原样存入 annotations（写回时直接消费，不用模板覆盖）
        if rationale:
            note = {'type': 'note', 'author': reviewer, 'text': rationale, 'at': _iso(_now())}
            p.annotations = [*list(p.annotations or []), note]
        db.add(p)

    decision_id = None
    if action == 'decide':
        options = body.get('options')
        if not isinstance(options, list) or not options:
            _err(422, 'action=decide 时 options 必填。你要做的是：传 [{"label":"方案A","note":"理由"}]')
        d = Decision(
            question=p.claim or p.anchor, context=p.quote,
            options=[{'label': str(o.get('label') or ''), 'note': str(o.get('note') or '')}
                     if isinstance(o, dict) else {'label': str(o), 'note': ''}
                     for o in options],
            recommendation=str(body.get('recommendation') or ''),
            status='open', task_id=p.task_id, source=p.id,  # source = RP-{id} = 点 ID 本身
        )
        db.add(d)
        db.flush()
        decision_id = d.id
        p.decision_id = decision_id

    if action == 'test':
        st = Subtask(task_id=p.task_id, title=f'[TC] {p.claim[:80]}', status='pending')
        db.add(st)
        db.flush()
        p.tc_refs = (p.tc_refs or []) + [st.id]

    # 不开会直裁时 meeting_id 为空：不写 discussion_id='' 的脏消息
    msg = None
    if p.meeting_id:
        msg = DiscussionMessage(
            discussion_id=p.meeting_id, author=reviewer,
            role=str(body.get('role') or 'product'),
            content=f'[{action}] {p.id} {p.claim}｜理由：{rationale or "无"}',
        )
        db.add(msg)
        db.flush()
    emit_event(db, type='review_decided', entity='review_point', entity_id=p.id,
               payload={'action': action, 'status': p.status, 'decision_id': decision_id,
                        'backfill': bool(backfill)})
    db.commit()
    return {'id': p.id, 'status': p.status, 'decision_id': decision_id,
            'message_id': str(msg.id) if msg else None}


# ── 18.6 meeting open ─────────────────────────────────────────────────────

@router.post('/meetings/open')
def open_meeting(body: dict, db: Session = Depends(get_session)):
    task_id = str(body.get('task_id') or '').strip()
    if not task_id:
        _err(422, 'task_id 必填。你要做的是：传任务 ID')
    _task_or_404(task_id, db)

    active = db.exec(select(Discussion).where(
        Discussion.task_id == task_id, Discussion.mode == 'review',
        Discussion.status == 'open')).first()
    if active:
        _err(409, f'任务已有 active 评审会议 {active.id}。你要做的是：用现有会议，勿重复创建')

    roles = body.get('roles') or ['product']
    if not isinstance(roles, list) or any(not isinstance(r, str) or not r.strip() for r in roles):
        _err(422, 'roles 必须是非空字符串数组。你要做的是：传 ["product","tech"]')
    allowed = {'product', 'tech', 'redteam', 'qa'}
    extra = set(roles) - allowed
    if extra:
        _err(422, f'roles 含不支持角色 {sorted(extra)}。你要做的是：只用 {sorted(allowed)}')

    pts = db.exec(select(ReviewPoint).where(
        ReviewPoint.task_id == task_id, ReviewPoint.status == 'shortlisted')).all()
    if not pts:
        _err(422, '无 shortlist 点，不能开会。你要做的是：先 PATCH /points/{id}/shortlist 勾选 5-10 个点')

    d = Discussion(
        task_id=task_id, topic=f'研发评审会 {task_id}',
        agent=str(body.get('actor') or 'user'), status='open', stage='review',
        mode='review', roles=roles,
        prompt_snapshot={'roles': roles, 'prompt_version': str(body.get('prompt_version') or 'current')},
    )
    db.add(d)
    db.flush()
    for p in pts:
        p.status = 'discussing'
        p.meeting_id = d.id
        p.updated_at = _now()
        db.add(p)
        db.add(DiscussionMessage(
            discussion_id=d.id, author='system', role='product',
            content=f'[{p.id}] {p.claim}｜锚点：{p.anchor}｜原文：{p.quote[:120]}',
        ))
    emit_event(db, type='review_meeting_opened', entity='discussion', entity_id=d.id,
               payload={'task_id': task_id, 'point_count': len(pts)})
    db.commit()
    return {'discussion_id': d.id, 'mode': 'review', 'roles': roles, 'point_count': len(pts)}


# ── 18.7 meeting close ────────────────────────────────────────────────────

@router.post('/meetings/{discussion_id}/close')
def close_meeting(discussion_id: str, body: dict, db: Session = Depends(get_session)):
    d = db.get(Discussion, discussion_id)
    if not d or d.mode != 'review':
        _err(404, f'评审会议 {discussion_id} 不存在。你要做的是：核对会议 ID 后重试')
    if d.status == 'closed':
        _err(409, '会议已关闭，重复关会不允许。你要做的是：查 GET 确认历史')

    decision = body.get('decision')
    if decision not in ('approve', 'reject', 'comment'):
        _err(422, 'decision 须为 approve/reject/comment。你要做的是：传合法结论')
    summary = str(body.get('summary') or '').strip()
    if decision in ('approve', 'reject') and len(summary) < 8:
        _err(422, f'approve/reject 需 ≥8 字 summary（当前 {len(summary)}）。你要做的是：写纪要摘要')

    pts = db.exec(select(ReviewPoint).where(ReviewPoint.meeting_id == discussion_id)).all()
    review = body.get('review') or {}
    gaps = []
    not_terminal = [p.id for p in pts if p.status not in TERMINAL]
    if not_terminal:
        gaps.append(f'还有 {len(not_terminal)} 点未终态：{",".join(not_terminal[:5])}')
    decisions = review.get('decisions') or []
    if not isinstance(decisions, list) or len(decisions) < 2:
        gaps.append('decisions 需 ≥2（采纳/修改 + 转 Decision 登记均计入）')
    items = review.get('action_items') or []
    if not isinstance(items, list) or not items:
        gaps.append('action_items 需 ≥1')
    if gaps:
        _err(409, '门控未过：' + '；'.join(gaps))

    # 五段 review（复用 discussions._validate_review 的结构门控）
    from mio_taskhub.api.discussions import _validate_review
    try:
        normalized = _validate_review(review)
    except HTTPException as e:
        _err(422, f'review 结构不合法：{e.detail}')

    subtask_ids = []
    for it in normalized['action_items']:
        st = Subtask(task_id=d.task_id, title=f'[评审行动] {it["action"][:80]}', status='pending')
        db.add(st)
        db.flush()
        subtask_ids.append(st.id)

    checklist = {p.id: p.status in ('resolved',) for p in pts}
    tr = TaskReview(
        task_id=d.task_id, decision=decision, checklist=checklist,
        summary=summary or normalized['suggestions'],
        comments=normalized['divergences'],
        artifacts=[p.source_path for p in pts if p.source_path],
        reviewer=str(body.get('reviewer') or body.get('actor') or 'user'),
    )
    db.add(tr)
    d.status = 'closed'
    d.review = normalized
    d.summary = summary or d.summary
    d.conclusions = summary or normalized['suggestions']
    d.ended_at = _now()
    db.add(d)
    emit_event(db, type='review_meeting_closed', entity='discussion', entity_id=d.id,
               payload={'task_review_id': tr.id, 'subtask_ids': subtask_ids})
    db.commit()
    return {'discussion_id': d.id, 'status': 'closed', 'task_review_id': tr.id,
            'subtask_ids': subtask_ids}


# ── 18.8 trace ────────────────────────────────────────────────────────────

@router.get('/meetings/{discussion_id}/trace')
def meeting_trace(discussion_id: str, point_id: str | None = None,
                  db: Session = Depends(get_session)):
    d = db.get(Discussion, discussion_id)
    if not d or d.mode != 'review':
        _err(404, f'评审会议 {discussion_id} 不存在。你要做的是：核对会议 ID 后重试')
    q = select(ReviewPoint).where(ReviewPoint.meeting_id == discussion_id)
    if point_id:
        q = q.where(ReviewPoint.id == point_id)
        if not db.exec(q).first():
            _err(404, f'评审点 {point_id} 不在会议 {discussion_id} 中。你要做的是：核对 RP-id')
    pts = db.exec(q).all()
    trace = []
    for p in pts:
        trace.append({
            'id': p.id, 'quote': p.quote, 'anchor': p.anchor,
            'version': p.source_version, 'status': p.status,
            'decision_id': p.decision_id, 'subtask_ids': p.tc_refs or [],
            'reviewer': p.reviewer, 'decided_at': _iso(p.decided_at),
        })
    return {'discussion_id': discussion_id, 'trace': trace, 'count': len(trace)}


# ── 18.9 write-back：评审决策写回原文档 ───────────────────────────────────

def _note_text(p: ReviewPoint) -> str:
    """批注原话：优先 annotations 的 note.text，兼容历史 reject_reason。"""
    for a in reversed(p.annotations or []):
        if isinstance(a, dict) and a.get('type') == 'note' and a.get('text'):
            return str(a['text'])
    return str(p.reject_reason or '') or '—'


def _md_cell(text) -> str:
    """表格单元格转义，避免原文里的 | / 换行破坏 Markdown 表格。"""
    return str(text or '').replace('|', '\\|').replace('\n', ' ').replace('\r', ' ')


def _decision_section(points: list, date_str: str) -> str:
    """按 kind 生成 `## 评审决策记录（date）` 章节（表格逐行=一条终态点）。"""
    lines = [
        f'## {WRITE_BACK_HEADING}（{date_str}）',
        '',
        '由研发评审会自动生成，理由为评审人批注原话。',
        '',
        '| 编号 | 待拍板事项 | 结论 | 理由 | Decision | 出处 |',
        '|---|---|---|---|---|---|',
    ]
    for p in points:
        brief = build_brief(p)
        ask = brief.get('ask') or p.claim or ''
        src = '%s · %s' % (p.source_kind or '', p.anchor or '')
        decision = p.decision_id or '—'  # 仅 action=decide 创建 Decision，其余点展示占位
        lines.append('| %s | %s | %s | %s | %s | %s |' % (
            _md_cell(p.id), _md_cell(ask),
            _md_cell(STATUS_LABEL.get(p.status, p.status)),
            _md_cell(_note_text(p)), _md_cell(decision), _md_cell(src)))
    return '\n'.join(lines) + '\n'


@router.post('/{task_id}/write-back')
def write_back(task_id: str, body: dict, db: Session = Depends(get_session)):
    """把已裁决评审点按 kind 写回原文档的「评审决策记录」章节（幂等替换）。"""
    from mio_taskhub.api.task_documents import write_task_doc

    t = _task_or_404(task_id, db)
    payload = body or {}

    terminal = db.exec(select(ReviewPoint).where(
        ReviewPoint.task_id == task_id, col(ReviewPoint.status).in_(TERMINAL)
    ).order_by(col(ReviewPoint.seq))).all()
    if not terminal:
        _err(422, '还没有已裁决的评审点。你要做的是：先逐条给出结论再写回')

    by_kind = {}
    for p in terminal:
        by_kind.setdefault(p.source_kind or '', []).append(p)

    requested = payload.get('kinds')
    if requested is None:
        kinds = list(by_kind.keys())
        skipped = []
    else:
        if not isinstance(requested, list) or not requested:
            _err(422, 'kinds 必须是非空数组。你要做的是：传 ["requirement","spec","api"] 的子集')
        if any(k not in EXTRACT_KINDS for k in requested):
            _err(422, 'kinds 含不支持的类型。你要做的是：只用 %s' % '/'.join(EXTRACT_KINDS))
        kinds = list(dict.fromkeys(requested))
        skipped = [k for k in kinds if not by_kind.get(k)]
        kinds = [k for k in kinds if by_kind.get(k)]

    date_str = _now().strftime('%Y-%m-%d')
    sections = {k: _decision_section(by_kind[k], date_str) for k in kinds}

    # 先把正文读入、章节算好（纯读），再进入会自行 commit 的 write_task_doc
    plans = []
    for k in kinds:
        content, _rel, _state = _doc_content(t, k)
        section = sections[k]
        replaced, n = _WRITE_BACK_SECTION_RE.subn(section.rstrip() + '\n', content or '')
        if n:
            new_content = replaced
        else:
            sep = '' if (not content or content.endswith('\n')) else '\n'
            new_content = (content or '') + sep + section
        plans.append((k, new_content))

    db.flush()
    written = []
    for k, new_content in plans:
        r = write_task_doc(task_id, {'content': new_content, 'mode': 'overwrite',
                                     'overwrite': True}, kind=k, db=db)
        written.append({'kind': k, 'path': r.get('path') or doc_path_of(t, k),
                        'point_count': len(by_kind[k])})

    emit_event(db, type='review_write_back', entity='task', entity_id=task_id,
               payload={'written': written})
    db.commit()
    return {
        'task_id': task_id,
        'written': written,
        'decision_record': {
            'heading': '%s（%s）' % (WRITE_BACK_HEADING, date_str),
            'sections': sections,
        },
        'skipped_kinds': skipped,
    }
