"""文档质量校验器（写阶段拦住空心文档）。

三层手段中「写阶段能自动解决」的部分：
- 结构完整性：QUALITY_SPEC 定义的必需章节是否存在、章节内是否残留模板指引注释
- 填充度：必需表格是否有数据行、全文 TODO/指引注释残留数
- 链接有效：markdown 链接指向的 workspace 内 .md 文件是否存在
- 追溯缺口：requirement 的 FR-n 是否被 test 用例矩阵引用（跨文档，报告层）

写阶段解决不了的（内容对错）交由生命周期 review 流程（doc_lifecycle.py）。

质量分：score = 100 - 20*errors - 5*warns（下限 0）。
门控：推进到 review/approved/done 时 errors 必须为 0（可 force 绕过留痕）。
"""

import re
from typing import Any

# kind -> 质量规格；未列入的 kind 无质量校验（quality=None）
#   sections: 必需 H2 章节标题（子串匹配，忽略编号）——缺失记 error（阻断状态推进）
#   section_any: [[别名1, 别名2, ...], ...]——每组任一标题命中即可（容忍命名差异）
#   recommended: 建议 H2 章节标题——缺失记 warn（不阻断，但计入评分）
#   min_table_rows: {章节标题子串: 最少数据行数}
#   detail_rule: 明细单元完整性（如「接口契约的每个接口」必须写全子块）
QUALITY_SPEC: dict[str, dict[str, Any]] = {
    'requirement': {
        'sections': ['文档信息', '背景与问题', '目标与非目标', '功能需求', '非功能需求',
                     '待拍板决策', '风险假设'],
        'min_table_rows': {'文档信息': 2, '功能需求': 1, '待拍板决策': 1, '风险假设': 1},
    },
    'architecture': {
        'sections': ['文档信息', '系统上下文', '总体架构', '关键数据流'],
        'min_table_rows': {'文档信息': 2},
    },
    'spec': {
        'sections': ['文档信息', '模块职责与边界', '详细设计', '待拍板决策', '风险假设'],
        'min_table_rows': {'文档信息': 2, '待拍板决策': 1, '风险假设': 1},
    },
    'data-model': {
        'sections': ['文档信息', '实体与字段', '状态机'],
        'min_table_rows': {'文档信息': 2, '实体与字段': 1},
    },
    # 接口契约是唯一一份「必须事无巨细」的文档：字段级、错误码级、示例级都要落地。
    # 因此必需章节数量最多，且额外用 detail_rule 约束「每个接口」都要写全四个子块。
    'api': {
        'sections': [
            '文档信息', '文档信息与范围', '环境与基础地址', '认证与鉴权', '通用响应结构',
            '统一错误码', '字段命名与类型规范', '幂等性与重试',
            '接口清单', '接口明细', '变更记录',
        ],
        'recommended': [
            '版本策略', '通用请求头', '分页', '时间 / 数值 / 空值约定', '枚举全集',
            '限流与配额', '超时与并发', '文件上传与下载', '安全与脱敏',
            '兼容性与废弃策略', '附录',
        ],
        'min_table_rows': {'文档信息': 2, '通用响应结构': 1, '统一错误码': 1, '接口清单': 1},
        'detail_rule': {
            'section': '接口明细',
            'unit_label': '接口',
            'min_units': 1,
            # 每个接口小节（### ）内必须有的子块（#### ）-> 最少表格数据行
            # 0 表示只要求该子块存在（如「示例」多为代码块，不强制表格）
            'unit_blocks': {'请求参数': 1, '响应字段': 1, '错误码': 1, '示例': 0},
            # D16：接口明细必须与「接口清单」表格一一对应，双向缺失都记 error。
            'check_listing': True,
        },
    },
    'test': {
        'sections': ['文档信息', '验收标准', '测试范围', '用例清单'],
        'min_table_rows': {'文档信息': 2, '用例清单': 1},
    },
    'runbook': {
        'sections': ['文档信息', '环境与依赖', '部署步骤', '回滚'],
        'min_table_rows': {'文档信息': 2},
    },
    # 计划（2026-12-02）：此前无规格 → check_content 返回 None、零校验，
    # 而 pre-push 又要求 plan approved，导致「写一行也能过」。计划必须回答三件事：
    # 做什么（批次/步骤）、怎么验（验收/测试）、什么时候算完（DoD/交付）。
    # 章节命名历史上极不统一（实施步骤/批次 A/阶段总览/步骤…），故用 section_any 容忍别名。
    'plan': {
        'sections': ['文档信息'],
        # D14（2026-12-02）：旧版只查「别名标题存在」，一节一词即可过门
        # （`## 阶段总览\n阶段` + `## 测试范围\n测试` + `## 风险控制\n风险` → 0 error）。
        # 每组别名命中后还要求最小实质内容（去空白/表格分隔线/修饰后 ≥8 字符），
        # 保证「写一行也能批准」不再成立。
        'section_any': [
            # 任务拆解：至少有一个批次/阶段/步骤章节
            {'aliases': ['实施步骤', '实施计划', '批次', '阶段', '步骤', '任务拆解',
                         '各阶段任务', '里程碑'], 'min_chars': 8},
            # 验收：怎么证明做完了
            {'aliases': ['验收', '验证', '测试', '证据映射', '用例清单', 'DoD',
                         '完成定义'], 'min_chars': 8},
            # 风险与回退：出问题怎么办（plan 的执行性关键）
            {'aliases': ['风险', '回退', '回滚', '应对', '缓解', '缓冲'], 'min_chars': 8},
        ],
        'recommended': ['改动清单', '涉及文件清单', '完成定义', '交付清单', '变更记录'],
        'min_table_rows': {'文档信息': 2},
    },
    # P0#2（2026-12-02）：以下三类有生命周期，但此前没有质量规格 →
    # check_content 返回 None，推进 accepted/released/resolved 等状态零校验。
    # 它们都不在 7 件套模板里（doc_chain 只生成 requirement/architecture/spec/
    # data-model/api/test/runbook），所以命名自由，用 section_any 容忍别名。
    'decision': {          # ADR：为什么这么决定
        'sections': [],
        'section_any': [
            ['背景', '问题', '上下文', 'context'],
            ['备选方案', '候选方案', '可选方案', '方案对比', '证伪依据', 'alternatives'],
            ['决策', '裁定', '结论', '决定', 'decision'],
            ['后果', '影响', '代价', '后续', 'consequences'],
        ],
        'recommended': ['文档信息', '决策依据', '重新启用条件', '变更记录'],
    },
    'milestone': {         # Release：发布了什么
        'sections': ['文档信息', '发布内容', '发布范围'],
        'section_any': [
            ['验收', '验证', '测试', '检查'],
            ['回滚', '回退', '应急', '降级'],
        ],
        'recommended': ['变更记录', '影响方', '发布时间'],
        'min_table_rows': {'文档信息': 2, '发布内容': 1},
    },
    'incident': {          # Incident：出了什么问题
        'sections': ['文档信息', '事件经过', '影响范围', '根因', '改进措施'],
        'recommended': ['时间线', '检测与响应', '教训', '变更记录'],
        'min_table_rows': {'文档信息': 2, '影响范围': 1, '改进措施': 1},
    },
}

# 状态机推进到这些目标状态时做质量门控（errors=0 才放行）。
# 2026-12-02 P0#2：此前手写 ('review','approved','done')，漏掉了 decision 的
# accepted/superseded、test 的 passed/failed、milestone 的 released、incident 的
# resolved/closed——这些状态推进完全绕开质量门（有生命周期却零校验）。
# 改为从 DOC_LIFECYCLE 派生「所有非初始态」：新增 kind/状态时自动覆盖，
# 不用再回头改这份清单。延迟 import 避免与 doc_chain / ratchet 形成循环依赖。
def _derive_gated_targets():
    from mio_taskhub.doc_lifecycle import DOC_LIFECYCLE, INITIAL_STATE
    return tuple(sorted({
        state
        for kind, lc in DOC_LIFECYCLE.items()
        for state in lc['states']
        if state != INITIAL_STATE.get(kind)
    }))


GATED_TARGETS = _derive_gated_targets()

# 「文档信息」元信息节（模板由 doc_chain.render_chain 统一注入；见 doc_chain.info_block）
INFO_TITLE = '文档信息'
INFO_DATETIME_PLACEHOLDER = 'YYYY-MM-DD HH:MM'
INFO_DATE_PLACEHOLDER = INFO_DATETIME_PLACEHOLDER   # 兼容旧引用
# 日期占位符判定：同时命中新格式（含时间）与旧格式（仅日期），避免历史文档漏检。
# 注意与下方 _PLACEHOLDER_WORD_RE（占位词）区分——曾因同名被后者覆盖，导致此检查静默失效。
_DATE_PLACEHOLDER_RE = re.compile(r'YYYY-MM-DD(?:[ T]HH:MM)?')

# 高规格文档的最低质量分：即使 errors=0，分数低于此线也不得推进（force 可绕过）。
# 依据：需求/设计/契约是全链里规格最严的三份，「0 error 但一堆章节缺失」不应算达标
# （2026-09-23：实测某任务 api 45 分、缺 11 个建议章节，仍被批准，故加分数底线）。
MIN_SCORE = {
    'requirement': 80,
    'spec': 80,
    'api': 80,
}

# D12（2026-12-02）：5/8 有规格 kind 没有分数底线，22 条注释残留 →
# 0 error + score=0 仍被门控放行。给所有未单独设线的 kind 一个兜底线。
# 不设成 80 是为了不误伤「章节齐、建议章节少写几条」的历史文档（每条 warn -5）。
DEFAULT_MIN_SCORE = 50


def min_score_for(kind: str) -> int:
    """该 kind 推进受控状态时的最低结构分；无规格 kind 返回 0（不设门）。"""
    if kind not in QUALITY_SPEC:
        return 0
    return int(MIN_SCORE.get(kind, DEFAULT_MIN_SCORE))

# 各章节「该写什么」——把质量问题反哺成写作指引（revision prompt 的素材）
SECTION_HINTS = {
    'requirement': {
        '背景与问题': '写清现状、痛点、为什么现在做；引用真实场景或数据，不写空话',
        '目标与非目标': '目标可衡量（有指标/状态）；非目标明确排除项，防止范围蔓延',
        '功能需求': '表格逐条列：FR-n 编号 + 需求描述 + 优先级(P0/P1/P2) + 可验收的验收标准；避免「支持xx等」模糊表述',
        '非功能需求': '性能给具体数值（QPS/延迟/容量），安全写清边界与鉴权要求',
        '边界与约束': '时间、资源、合规、依赖的既有系统约束',
    },
    'architecture': {
        '系统上下文': '画或写清系统与外部依赖的关系（谁调用谁、数据流向）',
        '总体架构': '分层/模块划分 + 各模块一句话职责；复杂逻辑给 mermaid 图',
        '关键技术决策（ADR 摘要）': '决策 + 备选方案 + 选择理由，可追溯（对应 decision 文档/ADR-n）',
        '关键数据流': '核心链路从请求到返回走一遍，标注存储与转换点',
    },
    'spec': {
        '模块职责与边界': '一句话说清做什么、不做什么；边界模糊是返工主因',
        '输入 / 输出': '明确入参出参（类型/格式），隐式依赖写出来',
        '详细设计': '类/函数/算法/时序；复杂分支给流程图；涉及文件列清单',
        '异常与边界情况': '枚举失败场景与处理方式（抛错/降级/重试）',
    },
    'data-model': {
        '实体与字段': '表格列全：字段/类型/约束(唯一键、非空)/说明；含状态字段的枚举值',
        '状态机': '转移表：当前状态+事件→下一状态+副作用；非法转移的处理方式写明',
        '完整性约束': '唯一键、外键、业务不变量（invariant）',
        '迁移策略': '存量数据怎么迁、失败怎么回滚',
    },
    'api': {
        # ── 必需章节 ──
        '文档信息与范围': '文档版本/契约版本/状态/最后更新/负责人/适用范围，并写清「明确不含」什么，防止被当成全量接口清单',
        '环境与基础地址': '每个环境一行（dev/staging/prod）给完整 Base URL，禁止写「同上」；经网关导致路径前缀被剥离或重写的必须写明',
        '认证与鉴权': '认证方式、凭证来源与传递位置、有效期与刷新、权限模型；401（未认证）与 403（越权）必须区分，并写明各自业务码',
        '通用响应结构': '成功失败共用同一外壳，逐字段给类型与必填；data 为 null 与 {} 的语义差异要写明；有返回裸数组/二进制的接口必须在此显式列为例外',
        '统一错误码': '每行写全 HTTP 状态 + 业务码 + 含义 + 触发条件 + 处理建议；禁止只写「参数错误」，要指明是哪个参数违反了哪条约束',
        '字段命名与类型规范': '命名风格（并给反例）、ID/布尔/金额/数组的类型约定；「字段缺失」与「显式 null」的区别必须写明——这是调用方最容易踩的坑',
        '幂等性与重试': '逐接口标明是否幂等、幂等键如何生成与有效期、重复提交返回什么；列出可安全重试与绝不可重试的状态码，给退避策略',
        '接口清单': '一行一个接口，列 Method + Path + 用途 + 权限 + 幂等 + 限流 + 关联状态；必须与接口明细一一对应，不允许只在清单出现而无明细',
        '接口明细': '每个接口一个「### <Method> <Path>」小节，必须含四个子块：请求参数 / 响应字段 / 错误码 / 示例；前三个子块各需一张有数据行的表',
        '变更记录': '每次改契约追加一行（日期 + 契约版本 + 变更内容 + 兼容/破坏 + 影响方），破坏性变更标出影响方并链接通知记录',
        # ── 建议章节 ──
        '版本策略': '版本放在哪里（路径/请求头/查询参数，选一种写明）、版本号规则、多版本并存与旧版本下线流程',
        '通用请求头': '表格列出每个 Header 的必填性/类型/默认值/说明；自定义追踪头要写明是否透传回响应',
        '分页': '分页与排序过滤的参数名、默认值、上限；响应分页字段含义；游标 vs 偏移的选择理由；超限是截断还是报错、报哪个码',
        '时间 / 数值 / 空值约定': '时间格式与时区（UTC 还是本地）、精度；数值范围与溢出处理；空值语义——这几项不统一会导致跨服务对接反复返工',
        '枚举全集': '全项目枚举集中登记（枚举名 + 取值 + 含义 + 出现在哪些接口），明细里只引用不重复定义；写明调用方必须能处理未知取值',
        '限流与配额': '逐范围给阈值/窗口/超限响应；429 是否带 Retry-After 要写明，否则调用方无法做退避',
        '超时与并发': '服务端处理超时与建议客户端超时；乐观锁字段与并发冲突响应；长任务是同步阻塞还是异步返回任务 ID + 轮询',
        '文件上传与下载': '上传方式（multipart/分片/预签名 URL）、单文件上限、允许类型、下载与鉴权方式；不涉及文件则整节删除而不是留空',
        '安全与脱敏': '敏感字段清单及脱敏规则、传输要求、日志禁止记录的字段、越权与注入防护',
        '兼容性与废弃策略': '明确定义什么算破坏性变更、什么算兼容变更；通知方式与提前期；废弃三阶段（标记→双写双读→下线）各阶段时长；契约校验方式',
        '附录': '状态码全集 / 错误码全集 / 枚举全集 / 数据字典，与正文保持一致；列出关联文档（状态模型、测试验收）链接',
    },
    'test': {
        '验收标准': '逐条对应需求规格的 FR-n 编号，全部 FR 被覆盖才可验收',
        '测试范围': '单元/集成/E2E 各层测什么、不测什么',
        '用例清单': 'TC-n 编号 + 覆盖的 FR-n + 前置/步骤/预期；编号必须能与需求对上',
        '验收流程': '谁验收、通过条件、不通过的回退路径',
    },
    'runbook': {
        '环境与依赖': '运行环境、版本要求、外部服务依赖写全（缺一项部署就卡）',
        '部署步骤': '从构建到上线的可执行命令序列，每步可复制粘贴执行',
        '回滚': '回滚触发条件 + 步骤；没有回滚方案的部署不算完成',
        '配置项': '表格列：配置名/默认值/说明',
    },
    'plan': {
        '实施步骤': '按批次/阶段拆解，每批写清：做什么、改哪些文件、产出什么、本批不做什么；编号与里程碑对齐',
        '验收': '写清怎么证明做完了：验证命令/端到端场景/通过标准，并能映射回 spec 的 TC-n',
        '风险': '风险 + 触发条件 + 缓冲/回退方案；「出错怎么办」缺位就不算可执行计划',
        '完成定义': 'DoD：全部 FR 实现、质量门通过、全量测试绿、打包/部署验证完成',
        '改动清单': '表格列：文件/模块 + 改动内容 + 所属批次，避免漏改和范围蔓延',
    },
    'decision': {
        '背景': '写清当时要解决什么、有哪些事实约束；用真实数据而非架构合理性代替需求验证',
        '备选方案': '至少列两个候选方案及各自代价；只有一个方案就写清「为什么不选另一个」',
        '决策': '明确选了什么、谁拍板、何时生效；结论要能被逐字引用',
        '后果': '写清采纳后的正面/负面后果与后续动作（含何时重新评估）',
    },
    'milestone': {
        '发布内容': '表格逐行列出本次发布的 FR / 改动 / 对应文档，能与 requirement 对上',
        '发布范围': '写清包含什么、明确不含什么，防止被当成全量清单',
        '验收': '发布后的验证步骤与通过标准；谁验、什么时候验',
        '回滚': '回滚触发条件 + 可执行步骤；没有回滚方案不算完成发布',
    },
    'incident': {
        '事件经过': '按时间顺序写发生了什么（触发、发现、扩散、止血），不要只写结论',
        '影响范围': '表格列：受影响对象 / 时长 / 影响面 / 恢复情况',
        '根因': '区分直接原因与根本原因；「人操作失误」不算根因，要追到机制缺陷',
        '改进措施': '表格列：措施 / 责任人 / 截止日期 / 验证方式；每条可追踪',
    },
}

# 分数的语义边界（2026-12-02）：score 只衡量「结构合规」——章节在不在、
# 表格有没有数据行、模板注释/占位词有没有残留、链接存不存在。它不验证内容对错，
# 也不衡量写得好不好。对外展示必须带这层语义，避免把 100 分读成「内容已验证」。
SCORE_SCOPE = ('章节完整性', '表格数据行', '模板残留', '占位词', '明细子块', '链接有效')


def score_semantic(score: int, errors, warns) -> str:
    """把数字分翻译成人话，明确「结构达标」不等于「内容已验证」。"""
    if errors:
        return '结构未达标'
    if warns:
        return '结构达标（有提示项）'
    return '结构达标（内容未验证）'


# error 文案的修法提示（按插入顺序匹配，越具体越靠前）
_ISSUE_HINTS = {
    '缺少必需章节': '补写该章节（见 hint）；确属不适用的章节可整节删除后重写，但必需章节不可缺',
    '缺少建议章节': '补写该章节（见 hint）能让契约更完整；确属不适用可留空缺省，但会扣分',
    '未填写': '把模板指引注释 <!-- --> 替换为实际内容；不适用的小节可删除',
    '占位词': '把 TBD/TODO/待补充/待定 等占位词替换为实际内容；'
              '决策表的「状态」列写「待定」是合法值、不受此限',
    '明细不足': '把每个接口写成一个独立小节「### <Method> <Path>」，直接从模板范例整块复制骨架',
    '子块': '接口小节内必须含 请求参数 / 响应字段 / 错误码 / 示例 四个「#### 」子块，'
            '且前三个各配一张至少 1 行数据的表——参数名、类型、必填、约束、示例都不能省',
    '表格数据行不足': '在表头下补数据行；确实无内容则说明该文档不适用此规格，需检查 kind 是否选对',
    '链接目标不存在': '修正链接路径，或先生成目标文档（taskhub_scaffold_docs 可一次补齐全链）',
    '缺少「': '按模板复制该子块的表头并逐行填全；字段级细节不能省',
}

_MD_LINK_RE = re.compile(r'\[[^\]]*\]\(([^)]+)\)')
_TABLE_SEP_RE = re.compile(r'^\|[\s:\-|]+\|\s*$')

# 占位词（2026-12-02 P0#3）：TBD/TODO/待补充 之类算内容为空，不能拿满分过门。
# 用整格/整句精确匹配（而非子串），避免误伤「待定稿」「TODO 列表的设计」这类真实内容。
_PLACEHOLDER_WORDS = ('tbd', 'todo', '待补充', '待填写', '待定', '待确认', 'xxx', '见附件', '同上', '待补')
_PLACEHOLDER_SINGLE = '|'.join(re.escape(w) for w in _PLACEHOLDER_WORDS)
# 单个占位词（TBD / 待补充 / TODO:），或「TODO: 待补充」这种前缀+占位词叠加
_PLACEHOLDER_WORD_RE = re.compile(
    r'^\s*(?:' + _PLACEHOLDER_SINGLE + r')'
    r'(?:\s*[：:]\s*(?:' + _PLACEHOLDER_SINGLE + r'))?\s*[：:]?\s*$',
    re.IGNORECASE,
)
# 表格里这些列的值本身就可以是「待定」（决策表状态列、风险表状态列），不算占位。
_PLACEHOLDER_META_COLS = ('状态', '结论', '决策', '决策人', '负责人', '优先级', '等级', '编号', '版本', '日期', '更新时间')
# 「键列」（项/字段/参数名）的值本身叫「待确认」是合法条目名，不是占位内容。
# 必须**精确**匹配：用子串会把「待拍板事项」也当成键列，反而漏掉真正的内容列。
_PLACEHOLDER_KEY_COLS = ('项', '字段', '参数', '名称', '键', '项名', '字段名',
                         'key', 'item', 'field', 'name')


def _is_placeholder_exempt_col(col: str) -> bool:
    c = str(col or '').strip().lower()
    return (any(meta in c for meta in _PLACEHOLDER_META_COLS)
            or c in _PLACEHOLDER_KEY_COLS)


# ── 标题匹配（D06 / D13）─────────────────────────────────────────────────
# 旧实现用 `name in title` 子串判断，两个方向都出过错：
#   - `功能需求` 命中 `非功能需求` → 真正的功能需求表空着也过门（漏检）
#   - `测试范围` 命中 `测试范围外事项` → 语义相反的标题也过门（漏检）
# 现在统一：去序号 / markdown 修饰后**精确相等**。历史命名差异走 section_any
# 显式别名表，不再用裸 `in` 隐式容忍。
_TITLE_NUM_RE = re.compile(
    r'^\s*(?:[（(]\s*\d+\s*[）)]|[一二三四五六七八九十百]+|\d+(?:\.\d+)*)\s*[.、．:：\s]*'
)
_MD_DECOR_RE = re.compile(r'[*_`~]')


def _norm_title(title: str) -> str:
    """标题归一化：去序号（1. / 2.3 / 一、/ （一））与 markdown 修饰。"""
    s = str(title or '').strip()
    s = _TITLE_NUM_RE.sub('', s)
    return _MD_DECOR_RE.sub('', s).strip()


def _title_matches(title: str, name: str) -> bool:
    return _norm_title(title) == _norm_title(name)


def _find_sections(sections, name):
    """按标题精确匹配取**所有**命中章节（D06：不得 next() 取首个）。"""
    return [(t, b) for t, b in sections if _title_matches(t, name)]


_FENCE_OPEN_RE = re.compile(r'^\s*(`{3,}|~{3,})')
_FENCE_CLOSE_RE = re.compile(r'^\s*(`{3,}|~{3,})\s*$')


def _sections_of(content: str):
    """解析 H2 章节标题 -> (标题行, 正文行列表)。

    D15（2026-12-02）：fenced code block 内的行以空行占位——代码块里的
    `| 假数据 |` 不是表格数据行，`## 假标题` 也不是章节。保留行占位不改
    行号，避免依赖索引的调用方错位。开启行允许带语言标记（` ```text `）。
    """
    out, cur_title, cur_body = [], None, []
    fence = None
    for line in content.splitlines():
        if fence is None:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                fence = m.group(1)
                if cur_title is not None:
                    cur_body.append('')
                continue
        else:
            m = _FENCE_CLOSE_RE.match(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            if cur_title is not None:
                cur_body.append('')
            continue
        if line.startswith('## '):
            if cur_title is not None:
                out.append((cur_title, cur_body))
            cur_title, cur_body = line[3:].strip(), []
        elif cur_title is not None:
            cur_body.append(line)
    if cur_title is not None:
        out.append((cur_title, cur_body))
    return out


_METHOD_PATH_RE = re.compile(r'^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/\S+)$', re.I)
_HTTP_METHODS = {'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'}


def _method_path(title: str):
    """从 `### [10.1] GET /api/v1/tasks` 抽 ('GET', '/api/v1/tasks')。

    历史文档用 `### 10.1 POST /reviews/extract` 这种带章节编号的标题，
    先过 `_norm_title` 去序号；不合规则返回 None。
    """
    m = _METHOD_PATH_RE.match(_norm_title(title))
    return (m.group(1).upper(), m.group(2)) if m else None


def _interface_listing(sections) -> set:
    """从「接口清单」章节表格抽 {(METHOD, path)}，用于与明细双向比对（D16）。

    列顺序不固定（既有 `Method | Path`，也有历史 `接口 | 方法`），
    逐单元格识别 HTTP 方法与以 / 开头的路径。
    """
    listed: set = set()
    for _t, body in _find_sections(sections, '接口清单'):
        for i, line in enumerate(body):
            s = line.strip()
            if not s.startswith('|') or _TABLE_SEP_RE.match(s):
                continue
            nxt = body[i + 1].strip() if i + 1 < len(body) else ''
            if _TABLE_SEP_RE.match(nxt):
                continue
            cells = [c.strip() for c in s.strip('|').split('|')]
            method = next((c.upper() for c in cells if c.upper() in _HTTP_METHODS), None)
            path = next((c for c in cells if c.startswith('/')), None)
            if method and path:
                listed.add((method, path.split()[0]))
    return listed


def _substance_len(lines) -> int:
    """章节正文的实质字符数：去空白、markdown 修饰、表格分隔线、HTML 注释。

    D14：别名命中不等于内容填满，`## 测试范围\n测试` 只有 2 个实质字符。
    """
    text = '\n'.join(lines)
    text = re.sub(r'<!--.*?-->', '', text, flags=re.S)
    text = re.sub(r'^\|[\s:\-|]+\|\s*$', '', text, flags=re.M)
    return len(re.sub(r'[\s*_`#>`~\[\]()]', '', text))


def _split_by_heading(lines, prefix='###'):
    """按指定级别的标题切分为 [(标题, 正文行列表)]。

    用于明细单元解析：prefix='###' 切接口小节，prefix='####' 切小节内的子块。
    更高级别的标题（#### 在 ### 切分时）会落入正文，不会误切。
    """
    out, cur, body = [], None, []
    marker = prefix + ' '
    for line in lines:
        if line.startswith(marker):
            if cur is not None:
                out.append((cur, body))
            cur, body = line[len(marker):].strip(), []
        elif cur is not None:
            body.append(line)
    if cur is not None:
        out.append((cur, body))
    return out


def _table_data_rows(body_lines):
    """章节内所有 markdown 表格的数据行总数（表头行与分隔行都不算）。

    判定规则：以 `|` 开头的行中，排除分隔行（`|---|`），排除「下一行是分隔行」
    的表头行，剩下的才是数据行。注意必须排除分隔行本身——否则 0 数据行的空表
    会被算成 1 行，导致 min_table_rows 永远满足（历史缺陷，2026-09-17 修复）。
    """
    rows = 0
    for i, line in enumerate(body_lines):
        s = line.strip()
        if not s.startswith('|') or _TABLE_SEP_RE.match(s):
            continue
        nxt = body_lines[i + 1].strip() if i + 1 < len(body_lines) else ''
        if _TABLE_SEP_RE.match(nxt):
            continue  # 表头行
        rows += 1
    return rows


def _section_body(section_body_lines):
    return '\n'.join(section_body_lines)


def _placeholder_hits(body_lines) -> list[str]:
    """章节正文里「占位而非内容」的行（P0#3）。

    两种命中：
    1. 整行（去 markdown 列表符号后）就是占位词，如 `- TODO: 待补充`、`TBD`；
    2. 表格数据行中，**内容列**（表头非元数据列）的单元格是占位词。
       元数据列（状态/决策人/优先级等）的值允许是「待定」，不算占位。

    返回命中描述列表（不含修法提示，由 _attach_hints 统一补）。
    """
    hits: list[str] = []
    header_cols: list[str] = []
    for i, line in enumerate(body_lines):
        s = line.strip()
        # —— 表格行 ——
        if s.startswith('|'):
            if _TABLE_SEP_RE.match(s):
                continue
            cells = [c.strip() for c in s.strip('|').split('|')]
            nxt = body_lines[i + 1].strip() if i + 1 < len(body_lines) else ''
            if _TABLE_SEP_RE.match(nxt):          # 表头行：记列名
                header_cols = cells
                continue
            for ci, cell in enumerate(cells):
                col = header_cols[ci] if ci < len(header_cols) else ''
                if _is_placeholder_exempt_col(col):
                    continue
                if _PLACEHOLDER_WORD_RE.match(cell):
                    hits.append(f'表格「{col or "第%d列" % (ci + 1)}」单元格「{cell}」是占位词')
            continue
        # —— 正文整行 ——
        stripped = re.sub(r'^\s*(?:[-*+]|\d+[.)])\s*', '', s)  # 去列表符号
        if stripped and _PLACEHOLDER_WORD_RE.match(stripped):
            hits.append(f'正文行「{s}」是占位词')
    return hits


def _hint_for(kind: str, msg: str) -> str:
    """按问题文案匹配修法提示；缺章节类附上该章节的写作指引。"""
    if '缺少必需章节' in msg:
        import re as _re
        m = _re.search(r'「(.+?)」', msg)
        sec = m.group(1) if m else ''
        return SECTION_HINTS.get(kind, {}).get(sec, '补写该章节；确属不适用可整节删除，但必需章节不可缺')
    for key, hint in _ISSUE_HINTS.items():
        if key in msg:
            return hint
    return '参照文档链模板（taskhub_scaffold_docs 可重新生成对照）'


def _attach_hints(kind: str, issues):
    return [f'{msg}（修法：{_hint_for(kind, msg)}）' for msg in issues]


def check_content(kind: str, content, ws_dir=None) -> dict[str, Any] | None:  # noqa: C901, PLR0912
    """校验一份文档内容，返回 {score, errors, warns, todo_left}（均含修法提示）。

    content 为 None（文件缺失）时返回单条 error。
    ws_dir 用于校验 markdown 链接指向的文件是否存在（None 则跳过链接检查）。
    """
    spec = QUALITY_SPEC.get(kind)
    if not spec:
        return None
    if content is None:
        return {'score': 0, 'label': '结构未达标',
                'errors': ['文档文件不存在或未写入（修法：PUT /doc 写入正文或 taskhub_scaffold_docs 生成骨架）'],
                'warns': [], 'todo_left': 0}

    errors, warns = [], []
    sections = _sections_of(content)
    titles = [t for t, _ in sections]

    # 1) 必需章节存在 + 章节内无残留模板指引注释 + 无占位词（P0#3）
    #    D13：标题精确匹配（去序号后相等），杜绝「测试范围外事项」命中「测试范围」。
    for req in spec['sections']:
        found = _find_sections(sections, req)
        if not found:
            errors.append(f'缺少必需章节「{req}」')
            continue
        for hit, body_lines in found:
            body = _section_body(body_lines)
            if '<!--' in body:
                errors.append(f'必需章节「{hit}」未填写（残留模板指引注释 <!-- -->）')
            for h in _placeholder_hits(body_lines):
                errors.append(f'必需章节「{hit}」{h}')

    # 1b) 语义必需组：任一别名命中即可（plan 等命名不统一的 kind）。
    #     别名表是显式容忍，仍用子串；但 D14 要求命中章节有最小实质内容。
    for entry in spec.get('section_any', []):
        if isinstance(entry, dict):
            aliases = tuple(entry.get('aliases') or ())
            min_chars = int(entry.get('min_chars') or 0)
        else:
            aliases, min_chars = tuple(entry), 0
        label = '/'.join(aliases[:2])
        hit = next(((t, b) for t, b in sections if any(a in t for a in aliases)), None)
        if hit is None:
            errors.append(f'缺少必需内容「{label}」：需有章节涵盖其中任一标题'
                          f'（{("、".join(aliases))}）')
        elif '<!--' in _section_body(hit[1]):
            errors.append(f'必需章节「{hit[0]}」未填写（残留模板指引注释 <!-- -->）')
        else:
            # P0#3：section_any 章节（plan 的实施步骤/验收/风险等）同样不能全是占位词。
            # 这些章节不在 spec['sections'] 里，上面的 1) 覆盖不到，必须单独查。
            for h in _placeholder_hits(hit[1]):
                errors.append(f'必需章节「{hit[0]}」{h}')
            if min_chars and _substance_len(hit[1]) < min_chars:
                errors.append(
                    f'必需章节「{hit[0]}」实质内容不足（去空白/修饰后 '
                    f'{_substance_len(hit[1])} 字 < {min_chars} 字）——'
                    '仅写标题或一两个词不算完成，需写清做什么/怎么验/出错怎么办')

    # 1a) 「文档信息」的『最后更新』不得留占位符（推进状态时系统会自动写入真实日期时间）
    info_hits = _find_sections(sections, INFO_TITLE)
    for _info_title, info_body in info_hits:
        if _DATE_PLACEHOLDER_RE.search(_section_body(info_body)):
            errors.append('「文档信息」的『最后更新』仍是占位符 %s'
                          '（修法：填真实日期时间；推进状态时系统会自动写入）'
                          % INFO_DATETIME_PLACEHOLDER)

    # 2) 必需表格数据行：D06 精确匹配 + 所有命中章节逐个校验（不得 next() 取首个）
    for tbl, min_rows in spec.get('min_table_rows', {}).items():
        for hit, body_lines in _find_sections(sections, tbl):
            if '<!--' not in _section_body(body_lines) and _table_data_rows(body_lines) < min_rows:
                errors.append(f'章节「{hit}」表格数据行不足（需 ≥{min_rows}）')

    # 2a) 建议章节缺失 → warn（不阻断，但计入评分）
    for rec in spec.get('recommended', []):
        if not any(rec in t for t in titles):
            warns.append(f'缺少建议章节「{rec}」')

    # 2b) 明细单元完整性：每个单元必须写全指定子块，且子块表格有数据行
    #     （接口契约的「每个接口都要有 请求参数/响应字段/错误码」就靠这条兜住）
    detail = spec.get('detail_rule')
    if detail:
        for _holder_title, holder_body in _find_sections(sections, detail['section']):
            if '<!--' in _section_body(holder_body):
                continue
            label = detail.get('unit_label', '单元')
            units = _split_by_heading(holder_body, '###')
            min_units = detail.get('min_units', 1)
            if len(units) < min_units:
                errors.append(f'{label}明细不足：需 ≥{min_units} 个（当前 {len(units)}）')
            # D16：接口小节标题必须是 `### <Method> <Path>`，任意 ### 不再算一个接口；
            # 且与「接口清单」表格做集合比对，双向缺失都记 error。
            legal: dict[tuple, str] = {}
            for u_title, u_body in units:
                mp = _method_path(u_title)
                if mp is None:
                    errors.append(
                        f'{label}小节「{u_title}」标题格式错误：'
                        '需写成「### <Method> <Path>」（如 `### GET /api/v1/tasks`）')
                    continue
                legal[mp] = u_title
                subs = _split_by_heading(u_body, '####')
                for block, min_rows in detail.get('unit_blocks', {}).items():
                    sub = next((b for t, b in subs if block in t), None)
                    if sub is None:
                        errors.append(f'{label}「{u_title}」缺少「{block}」子块')
                    elif min_rows and _table_data_rows(sub) < min_rows:
                        errors.append(
                            f'{label}「{u_title}」的「{block}」子块表格数据行不足（需 ≥{min_rows}）')
            if detail.get('check_listing'):
                listed = _interface_listing(sections)
                for mp in sorted(listed - set(legal)):
                    errors.append(f'接口清单登记了 {mp[0]} {mp[1]}，但接口明细缺少对应小节')
                for mp in sorted(set(legal) - listed):
                    errors.append(f'接口明细写了 {mp[0]} {mp[1]}，但未登记到接口清单')

    # 3) 链接有效（D17：断链计 error；绝对路径按 workspace 根解析）
    # todo_left 同时计入占位词（P0#3）：报告层能直接看到「还差多少没写」。
    todo_left = content.count('<!--') + sum(
        1 for _t, _b in sections for _h in _placeholder_hits(_b))
    if ws_dir:
        for m in _MD_LINK_RE.finditer(content):
            target = m.group(1).split('#')[0].strip()
            if not target or target.startswith(('http://', 'https://', 'mailto:')):
                continue
            if not target.lower().endswith('.md'):
                continue
            # 绝对路径按 workspace 根解析：/docs/a.md → ws_dir/docs/a.md
            rel = target.lstrip('/') if target.startswith('/') else target
            if not (ws_dir / rel).is_file():
                errors.append(f'链接目标不存在：{target}（修法：修正路径或先生成目标文档）')

    # 4) 可选章节的指引注释残留 → warn
    required_hits = {t for r in spec['sections'] for t, _ in _find_sections(sections, r)}
    for t, b in sections:
        if t not in required_hits and '<!--' in _section_body(b):
            warns.append(f'章节「{t}」仍有模板指引注释（未填或不需可删）')

    score = max(0, 100 - 20 * len(errors) - 5 * len(warns))
    return {'score': score, 'label': score_semantic(score, errors, warns),
            'errors': _attach_hints(kind, errors),
            'warns': _attach_hints(kind, warns), 'todo_left': todo_left}


def revision_prompt(kind: str, content, quality: dict) -> str | None:
    """把质量结果反哺成可执行的修订指令——写的人（agent 或人）直接照做重写。

    产出一段 markdown：问题清单（带修法）+ 保留范围说明 + 完成标准。
    无问题时返回 None（不需要修订）。
    """
    if not quality or (not quality['errors'] and not quality['warns']):
        return None
    lines = [f'# {kind} 文档修订指令', '',
             f"当前质量分 {quality['score']}/100（{len(quality['errors'])} 个阻断问题、"
             f"{len(quality['warns'])} 个提示）。", '']
    if quality['errors']:
        lines += ['## 必须修复（阻断状态推进）', '']
        lines += [f'- [ ] {e}' for e in quality['errors']]
        lines.append('')
    if quality['warns']:
        lines += ['## 建议修复', '']
        lines += [f'- [ ] {w}' for w in quality['warns']]
        lines.append('')
    lines += ['## 修订要求', '',
              '- 保留已填写的内容，只修改上述问题涉及的章节',
              '- 章节标题保留原文；不适用的小节整节删除（必需章节除外）',
              '- 完成标准：重新写入后 quality.errors 为空，即可推进文档状态',
              '- 写完后用 PUT /doc 重新提交，响应里的 quality 会实时更新']
    return '\n'.join(lines)


def traceability(req_content, test_content) -> dict:
    """需求 FR-n ↔ 测试用例矩阵交叉追溯：找出未被任何用例引用的 FR。

    两处修正（2026-12-02）：
    1. 原实现用 `fr not in test_text` 子串判断，「覆盖 FR-10」被误算成「覆盖 FR-1」；
    2. 覆盖面只认「用例清单」章节的**表格数据行**——正文叙述里顺带写「FR-2 也应
       覆盖」不等于真有 TC-n。门控用这个判定，正文误提必须不能放行。
    """
    frs = set(re.findall(r'\bFR-\d+\b', req_content or ''))
    covered: set[str] = set()
    for title, body in _sections_of(test_content or ''):
        if '用例清单' not in title:
            continue
        for i, line in enumerate(body):
            s = line.strip()
            if not s.startswith('|') or _TABLE_SEP_RE.match(s):
                continue
            nxt = body[i + 1].strip() if i + 1 < len(body) else ''
            if _TABLE_SEP_RE.match(nxt):       # 表头行
                continue
            covered.update(re.findall(r'\bFR-\d+\b', s))
    missing = sorted(frs - covered)
    return {'fr_total': len(frs), 'fr_uncovered': missing,
            'fr_covered': len(frs) - len(missing)}


def quality_of_file(kind: str, abs_path, ws_dir=None):
    """读文件后校验；文件不存在返回占位报告。"""
    try:
        content = abs_path.read_text(encoding='utf-8', errors='replace') if abs_path.is_file() else None
    except OSError:
        content = None
    return check_content(kind, content, ws_dir)


# ── 跨文档「待拍板决策」编号一致性 ──────────────────────────────────────
# D-1~D-n 是**同一任务内跨文档共享的编号空间**，不是每份文档自己的局部清单。
# 起因（2026-12-02）：requirement 定 D-1~D-5，次日写 spec 时未回读 D 表，
# 独立重排成另一份 D-1~D-5——同一 D-4 在两文档里含义不同。单文档质量门
# （章节/行数/FR↔TC 追溯）全绿也漏掉了，只有 review_extract 把两份的
# decision_point 并列提取后才肉眼比对发现。下面把这条约束变成机器校验。
_DECISION_ID_RE = re.compile(r'^D-\d+$')
# D10：章节改名「决策清单」就能绕过旧门（只认「待拍板决策」子串）。
# 这里用显式别名表 + 标题精确匹配（去序号），覆盖真实写法。
_DECISION_SECTION_ALIASES = ('待拍板决策', '决策清单', '决策点', '决策事项', '决策')


def decision_table(content: str) -> dict[str, str]:
    """从决策章节提取 {编号: 待拍板事项原文}。

    D10：① 章节名走别名表；② 编号单元格去 markdown 修饰（`**D-4**` → `D-4`）；
    ③ 事项去 markdown 修饰；④ 空事项也保留（由一致性检查记 error，不能静默判等）。
    """
    for title, body in _sections_of(content or ''):
        if not any(_title_matches(title, a) for a in _DECISION_SECTION_ALIASES):
            continue
        out: dict[str, str] = {}
        for i, line in enumerate(body):
            s = line.strip()
            if not s.startswith('|') or _TABLE_SEP_RE.match(s):
                continue
            nxt = body[i + 1].strip() if i + 1 < len(body) else ''
            if _TABLE_SEP_RE.match(nxt):       # 表头行（下一行是分隔行）
                continue
            cells = [c.strip() for c in s.strip('|').split('|')]
            if len(cells) < 2:
                continue
            did = _MD_DECOR_RE.sub('', cells[0]).strip()
            if _DECISION_ID_RE.match(did):
                out[did] = _MD_DECOR_RE.sub('', cells[1]).strip()
        return out
    return {}


def _norm_decision(text: str) -> str:
    """事项归一化：忽略空白/标点/markdown 修饰，只比实质文字。"""
    return re.sub(r'[\s\W_]+', '', str(text or '')).lower()


def check_decision_consistency(docs: dict[str, str]) -> dict:
    """校验同一任务内跨文档 D 编号含义一致。requirement 是权威源。

    规则：
    1. requirement 的 D 表不存在 → 无权威源，返回 checked=False（不误报）
    2. 其他文档的 D 编号不在 requirement → error（新增决策必须先登记权威源）
    3. 同一编号在不同文档事项不同 → error（同一编号必须指向同一事项）

    docs: {kind: 文档正文}。只检查含合法 D 编号表的文档，没有决策表的
    文档（api/test/runbook 等）自动跳过。

    D10（2026-12-02）：① 任一文档有 D 编号表但 requirement 无表 → error
    （旧版 checked=False 静默跳过，正是用户遇到的错位换马甲）；② 空事项
    计 error（旧版两文档都空 → 判等通过）。
    """
    req_content = docs.get('requirement')
    authoritative = decision_table(req_content or '')
    all_tables = {kind: decision_table(text or '') for kind, text in docs.items()}
    if not authoritative:
        others = {k: rows for k, rows in all_tables.items() if k != 'requirement' and rows}
        if not others:
            return {'checked': False, 'errors': [], 'authoritative': {}, 'per_doc': {}}
        if req_content is None:
            # requirement 文档本身不存在（历史任务 / 只写了 spec）：没有权威源可对照，
            # 不误拦；但 requirement 文档存在却没写 D 表 → 下面记 error（D10）。
            return {'checked': False, 'errors': [], 'authoritative': {}, 'per_doc': {}}
        errors = [
            f"{k} 有 {len(rows)} 条待拍板决策但 requirement 没有权威 D 表："
            "编号空间由 requirement 独占，先在 requirement 登记 D-1~D-n 再回读"
            for k, rows in sorted(others.items())
        ]
        return {'checked': True, 'errors': errors, 'authoritative': {},
                'per_doc': {k: dict(v) for k, v in others.items()}}
    ref = {did: _norm_decision(matter) for did, matter in authoritative.items()}
    errors = [f'requirement 的待拍板决策 {did} 事项为空：权威源不得留空事项'
              for did, matter in authoritative.items() if not matter]
    per_doc = {'requirement': dict(authoritative)}
    for kind in sorted(docs):
        if kind == 'requirement':
            continue
        rows = all_tables.get(kind) or {}
        if not rows:
            continue
        per_doc[kind] = dict(rows)
        for did, matter in rows.items():
            if not matter:
                errors.append(f'{kind} 的待拍板决策 {did} 事项为空：不能靠空事项判等通过')
            if did not in ref:
                errors.append(
                    f"{kind} 的待拍板决策 {did}「{matter}」未在 requirement 登记："
                    f"编号空间由 requirement 独占，新增决策先在 requirement 追加，"
                    f"再回读到 {kind}")
            elif _norm_decision(matter) != ref[did]:
                errors.append(
                    f"{kind} 的待拍板决策 {did} 与 requirement 含义不一致："
                    f"requirement=「{authoritative[did]}」，{kind}=「{matter}」；"
                    f"同一编号必须指向同一事项")
    return {'checked': True, 'errors': errors,
            'authoritative': dict(authoritative), 'per_doc': per_doc}
