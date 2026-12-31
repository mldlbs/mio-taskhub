"""研发评审会：rule-only 评审点提取器（正式模块）。

由 E:/tmp/review-meeting-docs/probe_batch_v2.py 转正。
不调 LLM、不写库，只按文档结构铺候选点；LLM 增强在调用方做。

固化下来的规则修复（勿回退，均有 H5 回放证据）：
1. 泛化铺点：不硬编码章节名，按 H2 → H3 → H4 → 表格行/列表项逐层下钻。
   H3 内有 ≥2 个 H4 必须下钻（§5.2 任务卡曾被吞成 1 点，N5 命中 0%）。
2. 表格 AND 列表并存：H3 内两者都逐条铺点（原 if/else 让 §4.3 列表全丢，N1 漏 5 项）。
3. 元信息过滤：SKIP_SECTIONS 整节跳过；META_ROW_KEYS 过滤 key/value 行。
4. 短标题过滤：仅过滤「编号+短词」且 quote 无结构化数据的空标题；
   短标题但下面有表格/列表的（§7.1 依赖、§7.2 待确认项）必须保留。
5. 内容指纹去重：norm() 归一化后全局去重，同内容只留一个点（NFR 行不改章节名）。
6. 版本口径：sha256: 前缀 + 16 位摘要，与 ReadEvidence 同源。

幂等：同 content + 同 task_id → 同 id 集合；quote 取全量列表项（600 字），不截断。
"""
import hashlib
import re

from ..doc_quality import _sections_of, _split_by_heading

MAX_PER_SECTION = 12
QUOTE_MAX = 600
CLAIM_MAX = 120

SKIP_SECTIONS = (
    '文档信息', '变更记录', '附录', '实施记录', '校验记录', '路径核对记录',
)

META_ROW_KEYS = (
    '文档版本', '最后更新', '状态', '编写日期', '维护者', '需求编号',
    '承接任务', '算法依据', '关联文档', '覆盖模块', '后端模块', '负责人',
    '适用范围', '契约版本', '任务', '评审日期', '版本', '日期', '作者',
)

HIGH_KW = ('待确认', '依赖', '风险', '缺失', '否决', '异常', '边界', '冲突',
           '遗留', '未定', '不确定', '阈值', '判据', '主键', '鉴权', 'p95',
           '超时', 'observe')
MED_KW = ('fr-', 'nfr-', '接口', '字段', '幂等', '回差', '采样', '昼夜')


def document_version(content: str) -> str:
    """正文版本：sha256: + 16 位摘要（与 ReadEvidence 同口径）。"""
    return 'sha256:' + hashlib.sha256(content.encode('utf-8')).hexdigest()[:16]


def task8_of(task_id: str) -> str:
    """从 task_id 取 8 位 hex，用作 RP-id 中段；不足补 0。"""
    m = re.search(r'[0-9a-fA-F]{2,8}', str(task_id))
    raw = m.group(0) if m else hashlib.md5(str(task_id).encode('utf-8')).hexdigest()  # noqa: S324
    return raw.lower().zfill(8)[:8]


def _cells_of(line: str) -> list:
    return [c.strip() for c in line.strip().strip('|').split('|')]


def _is_sep(cells: list) -> bool:
    return bool(cells) and all(re.fullmatch(r':?-{2,}:?', c) for c in cells)


def data_rows(body: list) -> list:
    """表格数据行（跳过表头与分隔行），返回 [(行号, 拼接文本)]。"""
    out, seen_sep = [], False
    for i, line in enumerate(body):
        s = line.strip()
        if not s.startswith('|'):
            continue
        cells = _cells_of(s)
        if _is_sep(cells):
            seen_sep = True
            continue
        if not seen_sep:
            continue
        out.append((i, ' / '.join(cells)))
    return out


def list_items(body: list) -> list:
    """markdown 列表项，返回 [(行号, 原文行)]。"""
    return [(i, line.strip()) for i, line in enumerate(body)
            if re.match(r'^\s*[-*]\s+', line)]


def is_meta_row(claim: str) -> bool:
    """两列 key/value 行且 key 命中元信息词 → True。"""
    parts = [p.strip() for p in claim.split('/')]
    if len(parts) == 2 and len(parts[0]) <= 12:
        return any(k == parts[0] or k in parts[0] for k in META_ROW_KEYS)
    return False


def is_bare_short_heading(claim: str, quote: str) -> bool:
    """过滤「编号+短词」且 quote 无结构化数据的空标题。

    修 2026-11-26：原实现按标题长度一律过滤，误杀 §7 依赖/待确认项
    （下面有表格）。判据必须同时看 quote 是否只有标题本身。
    """
    if not re.match(r'^\d+(?:\.\d+)+\s', claim.strip()):
        return False
    stripped = re.sub(r'^\d+(?:\.\d+)*\s*', '', claim.strip())
    if len(stripped) > 8:
        return False
    return not (quote and quote.strip() != claim.strip())


# 顺序即优先级。first 为 False 时只看标题，True 时看正文+标题。
_KIND_RULES: tuple[tuple[str, str, bool], ...] = (
    (r'\bnfr\s*[-–]?\s*\d', 'nfr', True),
    (r'\bfr\s*[-–]?\s*\d', 'fr_contract', True),
    (r'\bac\s*[-–]?\s*\d', 'acceptance', True),
    (r'\bc\s*[-–]\s*\d|\bq\d', 'risk_assumption', True),
    (r'错误码|\b[45]\d\d\b', 'error_contract', True),
    (r'幂等|重试', 'idempotency', False),
    (r'兼容|废弃|deprecat', 'compat', False),
    (r'范围|边界', 'scope_boundary', False),
    (r'认证|鉴权', 'premise', True),
    (r'超时|并发|性能', 'risk', False),
    (r'待拍板|决策', 'decision_point', False),
    (r'风险假设|假设|依赖|待确认|遗留|风险', 'risk_assumption', False),
    (r'接口|枚举', 'functional', False),
    (r'非功能', 'nfr', False),
    (r'数据|字段', 'data_rule', False),
)


def infer_kind(text: str, title: str) -> str:
    """按行内容 + 章节标题推断类型，不依赖硬编码章节名。"""
    s = (text + ' ' + title).lower()
    for pattern, kind, scan_body in _KIND_RULES:
        if re.search(pattern, s if scan_body else title.lower()):
            return kind
    return 'section_gap'


def infer_risk(text: str, title: str) -> str:
    s = (text + ' ' + title).lower()
    if any(k in s for k in HIGH_KW):
        return 'high'
    if any(k in s for k in MED_KW):
        return 'medium'
    return 'low'


def norm(claim: str) -> str:
    """内容指纹归一化：去标点空白，用于跨文档去重。"""
    return re.sub(r'[\s\*`\|\-—–/（）()【】\[\]：:，,。.]', '', claim).lower()


# ── 人工评审点清单（curated）────────────────────────────────────────────
# 与 rule 铺点的分工：rule 负责「从文档结构发现候选」，curated 负责
# 「把人工已分好组的评审清单逐行搬进候选池」。规则层不归纳、不判断、
# 不改写措辞；分组/出处/默认/影响原样带出，供评审会直接裁决。
CURATED_HEADING = '评审点清单'
_CURATED_GROUP_KIND = {
    '必须拍板': 'decision_point',
    '需实测': 'premise',
    '文档冲突': 'compat',
    '目录数据': 'data_rule',
    '验收工程': 'acceptance',
}
_CURATED_GROUP_RISK = {
    '必须拍板': 'high',
    '需实测': 'high',
    '文档冲突': 'medium',
    '目录数据': 'medium',
    '验收工程': 'low',
}


def extract_curated_points(content: str, kind: str | None = None) -> list:
    """从「评审点清单」章节逐行搬运人工评审点。

    约定：六列表格 `编号 | 分组 | 评审点 | 出处 | 现状/默认 | 影响/阻塞批次`。
    与 rule 点的区别：
      1. origin=curated，不参与开放语义（_OPEN_RE）过滤——清单本身即人工筛过的待评审项；
      2. dedup_key 带 `curated:` 前缀，避免与规则铺出的同一行撞指纹；
      3. claim 保留「编号 + 评审点」原文，quote 保留整行六列，不改写措辞。
    章节不存在或列数不足时返回 []，不影响 rule 铺点。
    """
    out = []
    for title, body in _sections_of(content):
        if CURATED_HEADING not in title:
            continue
        seen_sep = False
        for ri, line in enumerate(body):
            s = line.strip()
            if not s.startswith('|'):
                continue
            cells = _cells_of(s)
            if _is_sep(cells):
                seen_sep = True
                continue
            if not seen_sep or len(cells) < 6:
                continue  # 表头或未分列的行
            no, group, point, source, status, impact = [c.strip() for c in cells[:6]]
            if not no or no == '编号':
                continue
            claim = '%s %s' % (no, point)
            out.append({
                'kind': _CURATED_GROUP_KIND.get(group, 'decision_point'),
                'risk': _CURATED_GROUP_RISK.get(group, 'medium'),
                'section': title,
                'anchor': '评审点清单 %s 表L%d' % (group, ri + 1),
                'claim': claim[:CLAIM_MAX],
                'quote': ' / '.join(cells)[:QUOTE_MAX],
                'dedup_key': 'curated:' + norm(claim),
                'origin': 'curated',
                'status': 'candidate',
                'source_kind': kind,
                'group': group,
                'source': source,
                'status_text': status,
                'impact': impact,
            })
    return out


def _pave_section(body, anchor, limit=None):
    """把一段正文铺成 [(anchor_suffix, claim, quote)]。

    递归下钻：H3 → H4 → 表格行 + 列表项，每一层都检查，不再以
    「子节数量 >=2」为前提（单 H3 下仍有 H4 任务卡是真实场景）。
    """
    out = []
    subs = _split_by_heading(body, '###')
    if len(subs) >= 2:
        for h, hb in subs:
            out.extend(_pave_section(hb, anchor + ' > ' + h, limit))
        return out
    h4s = _split_by_heading(body, '####')
    if len(h4s) >= 2:
        for h4, h4b in h4s:
            items = list_items(h4b)
            sub_line = ' '.join(x[1] for x in items) if items else ' / '.join(x[1] for x in data_rows(h4b))
            out.append((anchor + ' > ' + h4, h4[:CLAIM_MAX], sub_line[:QUOTE_MAX]))
        return out
    rows = data_rows(body)
    items = list_items(body)
    for ri, claim in rows:
        out.append((anchor + ' 表L%d' % (ri + 1),
                    claim[:CLAIM_MAX], claim[:QUOTE_MAX]))
    for li, line in items:
        claim = re.sub(r'^\s*[-*]\s+', '', line)
        out.append((anchor + ' 列L%d' % (li + 1),
                    claim[:CLAIM_MAX], line[:QUOTE_MAX]))
    if not rows and not items:
        head = anchor.split(' > ')[-1]
        out.append((anchor, head[:CLAIM_MAX], head[:200]))
    return out


# 决策焦点模式：只保留真正需要拍板的开放项，章节陈述不进待拍板池。
# section_gap 是「按章节机械铺出来的陈述」，不是待决事项（实测占 53%）；
# 开放语义命中才留下，避免把 600 条噪音推给用户逐条圈定。
DECISION_FOCUS_KINDS = frozenset({
    'decision_point', 'nfr', 'risk_assumption', 'scope_boundary',
    'error_contract', 'idempotency', 'compat', 'premise', 'risk',
    'fr_contract', 'api_contract', 'data_rule', 'acceptance', 'functional',
})
# 明确已裁决/纯事实陈述，即使 kind 命中也不进决策焦点池
_SETTLED_RE = re.compile(
    r'已裁决|已关闭|已解除|已定稿|已纠正|已按|裁决闭环|原口径作废|'
    r'变更记录|版本号|最后更新|文档版本'
)
# 开放（未决）语义：命中才说明这条需要人拍板
_OPEN_RE = re.compile(
    r'待确认|待定|暂定|未定|无源|无数据源|未定稿|待用户|待补|暂缓|'
    r'待建立|待抽检|待核实|需.{0,4}确认|来源未|不处处成立|未抽样|'
    r'未核查|未验证|未率定|不可控|长期无源|否决|冲突|要不要|是否'
)


def _decision_focus_keep(claim: str, quote: str, kind: str) -> bool:
    """决策焦点模式下是否保留该点。

    所有类型（含契约类与 section_gap 章节陈述）都必须命中开放语义才保留，
    且排除已裁决/纯事实陈述。理由：实测契约类默认全保留会把 203 条纯 FR
    规格行灌进待拍板池，用户逐条圈定不可操作。
    """
    if kind not in DECISION_FOCUS_KINDS:
        return False
    text = '%s %s' % (claim or '', quote or '')
    if _SETTLED_RE.search(text):
        return False
    return bool(_OPEN_RE.search(text))


def extract_review_points(content: str, task_id: str, kind: str | None = None,
                          decision_focus: bool = False,
                          include_curated: bool = False):
    """按文档结构铺评审点。

    返回 (points, stats)。points 每项含：
    id / kind / risk / section / anchor / claim / quote /
    dedup_key / origin=rule / status=candidate。
    stats 含 dup / sections（章节铺点统计）。

    decision_focus=True 时只保留带开放语义的决策点（章节陈述不进池），
    供研发评审会「待拍板清单」使用；默认 False 保持全量铺点（H5 回放口径）。
    include_curated=True 时把「评审点清单」章节的人工条目逐行搬运进池，
    这些点不受 decision_focus 过滤；默认 False 保持既有口径不变量。
    """
    sections = _sections_of(content)
    prefix = task8_of(task_id)
    points = []
    seen = set()
    dup_count = 0
    seq = 0
    section_stats = []

    # curated 先于 rule 铺点入池，占住低序号；dedup_key 带前缀不会撞 rule 指纹。
    if include_curated:
        for cp in extract_curated_points(content, kind=kind):
            key = cp['dedup_key']
            if not key or key in seen:
                continue
            seen.add(key)
            seq += 1
            cp['id'] = 'RP-%s-%02d' % (prefix, seq)
            cp['seq'] = seq
            points.append(cp)
        section_stats.append(('评审点清单', seq, 'curated'))

    for title, body in sections:
        if any(k in title for k in SKIP_SECTIONS):
            section_stats.append((title, 0, 'skip-meta'))
            continue

        units = _pave_section(body, title)
        added = 0
        for anchor, claim, quote in units:
            if is_meta_row(claim) or is_bare_short_heading(claim, quote):
                dup_count += 1
                continue
            key = norm(claim)
            if not key or key in seen:
                dup_count += 1
                continue
            seen.add(key)
            # 决策焦点模式把 anchor（含 H3/H4 标题）纳入分类，避免
            # 「待确认项」小节的行因只看 H2 标题被误判成 section_gap。
            infer_title = (title + ' ' + anchor) if decision_focus else title
            p_kind = infer_kind(claim, infer_title)
            if decision_focus and not _decision_focus_keep(claim, quote, p_kind):
                dup_count += 1
                continue
            seq += 1
            points.append({
                'id': 'RP-%s-%02d' % (prefix, seq),
                'kind': p_kind,
                'risk': infer_risk(claim, title),
                'section': title,
                'anchor': anchor,
                'claim': claim,
                'quote': quote,
                'dedup_key': key,
                'origin': 'rule',
                'status': 'candidate',
                'source_kind': kind,
            })
            added += 1
        section_stats.append((title, added, 'recursive'))

    return points, {'dup': dup_count, 'sections': section_stats}
