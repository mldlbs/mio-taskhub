import enum
import uuid
from datetime import datetime

from sqlalchemy import JSON, Column, Text, UniqueConstraint
from sqlmodel import Field, SQLModel

from mio_taskhub.utils import _now


def _uuid() -> str:
    return str(uuid.uuid4())[:8]


def _uuid_full() -> str:
    """审批查漏快照主键：完整 uuid（审计留痕，不用 8 位短 id）。"""
    return str(uuid.uuid4())


def _iso_now_str() -> str:
    """审批查漏快照时间戳：ISO8601 字符串（规格 §2.7）。"""
    return _now().isoformat()

class TaskState(str, enum.Enum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    RUNNING = "running"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BLOCKED_FAILED = "blocked_failed"

    @classmethod
    def can_transition(cls, src: "TaskState", dst: "TaskState") -> bool:
        valid = {
            cls.QUEUED:      {cls.CLAIMED, cls.CANCELLED},
            cls.CLAIMED:     {cls.RUNNING, cls.QUEUED, cls.FAILED},
            cls.RUNNING:     {cls.COMPLETED, cls.FAILED, cls.RETRYING, cls.CLAIMED},
            cls.RETRYING:    {cls.QUEUED, cls.FAILED},
            cls.COMPLETED:   set(),
            cls.FAILED:      {cls.RETRYING},
            cls.CANCELLED:   set(),
        }
        return dst in valid.get(src, set())

class TaskStage(str, enum.Enum):
    BRAINSTORMING = "brainstorming"
    DESIGN = "design"
    PLANNING = "planning"
    READY = "ready"
    IMPLEMENTING = "implementing"
    REVIEW = "review"
    DONE = "done"
    CANCELLED = "cancelled"   # 持久化专用：apply_transition 在 to_state=CANCELLED 时写入；
                              # 读取时 _orm_to_status_stage 映射为 BRAINSTORMING（status.py 无 cancelled stage）

    @classmethod
    def can_advance(cls, src: "TaskStage", dst: "TaskStage") -> bool:
        if dst == cls.CANCELLED:
            return src not in (cls.CANCELLED, cls.DONE)
        valid = {
            cls.BRAINSTORMING: {cls.DESIGN},
            cls.DESIGN: {cls.PLANNING},
            cls.PLANNING: {cls.READY},
            cls.READY: {cls.IMPLEMENTING},
            cls.IMPLEMENTING: {cls.REVIEW},
            cls.REVIEW: {cls.DONE},
        }
        return dst in valid.get(src, set())

class TaskKind(str, enum.Enum):
    NORMAL = "normal"
    CHANGE_TRACKING = "change_tracking"
    REVIEW = "idea_review"

class SubtaskStatus(str, enum.Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    BLOCKED = "blocked"

class RefType(str, enum.Enum):
    BRANCH = "branch"
    COMMIT = "commit"
    PR = "pr"
    TAG = "tag"

class ActorType(str, enum.Enum):
    """M1: 转换执行者类型。"""
    USER = "user"
    AGENT = "agent"
    SYSTEM = "system"

class RunState(str, enum.Enum):
    CLAIMED = "claimed"
    RUNNING = "running"
    RETRYING = "retrying"
    FINISHED = "finished"

class AgentStatus(str, enum.Enum):
    ONLINE = "online"
    OFFLINE = "offline"
    BUSY = "busy"
    IDLE = "idle"

class TaskTemplate(SQLModel, table=True):
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    title: str = Field(index=True)
    description: str = ""
    author: str = ""
    category: str = ""
    priority: int = 0
    est_duration_min: int = 30
    est_cost_min: int = 60
    target_agent_type: str | None = None
    acceptance_criteria: str = ""
    files_template: list = Field(default_factory=list, sa_column=Column(JSON))
    deliverables_template: list = Field(default_factory=list, sa_column=Column(JSON))
    stages: list = Field(default_factory=list, sa_column=Column(JSON))
    dependencies: list = Field(default_factory=list, sa_column=Column(JSON))
    labels: list = Field(default_factory=list, sa_column=Column(JSON))
    is_public: bool = True
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
    version: int = 1
    tags: list = Field(default_factory=list, sa_column=Column(JSON))

class TaskTemplateVersion(SQLModel, table=True):
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    template_id: str = Field(index=True)
    version: int = Field(default=1, index=True)
    content: dict = Field(default_factory=dict, sa_column=Column(JSON))
    changes: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_by: str = ""
    created_at: datetime = Field(default_factory=_now)
    description: str = ""

class Task(SQLModel, table=True):
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    title: str
    description: str = ""
    target_agent_type: str | None = None
    fallback_after: int | None = None  # 从 created_at 起算的秒数，超过后允许非目标 agent 领取
    priority: int = 0
    schedule_type: str = "once"
    run_at: datetime | None = None
    cron_expr: str | None = None
    est_duration_min: int = 30
    depends_on: list = Field(default_factory=list, sa_column=Column(JSON))
    state: TaskState = TaskState.QUEUED
    timeout_min: int | None = None
    max_retries: int = 3
    task_kind: TaskKind = TaskKind.NORMAL
    attempt: int = 0
    retry_at: datetime | None = Field(default=None, index=True)
    retry_count: int = 0
    acceptance_criteria: str = ""
    due_at: datetime | None = None
    labels: list = Field(default_factory=list, sa_column=Column(JSON))
    project: str = ""
    workspace: str = ""
    files: list = Field(default_factory=list, sa_column=Column(JSON))
    deliverables: list = Field(default_factory=list, sa_column=Column(JSON))
    stage: TaskStage = TaskStage.READY
    spec_path: str = ""
    plan_path: str = ""
    doc_paths: dict = Field(default_factory=dict, sa_column=Column(JSON))  # kind -> path（见 doc_paths.py）；spec/plan 与旧列保持同步
    doc_statuses: dict = Field(default_factory=dict, sa_column=Column(JSON))  # kind -> {state, at, note}（见 doc_lifecycle.py）
    # 文档链门控豁免（2026-10-10 审计 P0-1）。True = 不受 LIFECYCLE_GATE 约束。
    # **默认 False = 新建任务必须把 requirement/spec/api/plan 推进到 approved 才能进下一阶段。**
    # 迁移会把「加此列之前已存在」的历史任务全部置 True，保证存量行为不变；
    # 之后新建的任务默认受门控约束。历史任务如需恢复约束，置 False 即可。
    doc_gate_exempt: bool = False
    # 窄门禁豁免（2026-10-21 任务 d468e633 FR-10）。True = 本任务不参与
    # 「声明成功但零改动」拦截。迁移会把加此列之前已存在的存量任务全部置 True，
    # 保证迁移前行为不变；之后新建的任务默认受门禁约束。
    diff_gate_exempt: bool = False
    review_result: str = ""
    idea_id: str = Field(default="", index=True)   # 拆解来源 idea
    # P2a 任务层级（doc: task-decomposition-phase2-spec.md）
    # parent_id 为空 = 顶层任务；只允许一层（子任务不能再有子任务）。
    # role: leaf=普通任务（存量默认）、child=可领取的子任务、main=主任务（普通 worker 不可领）。
    parent_id: str | None = Field(default=None, index=True)
    role: str = Field(default="leaf")
    # P2b 拆分校验（doc: task-decomposition-phase2-spec.md）
    # complexity 只是声明与提示，NULL = 未分类；不自动改写。
    complexity: str | None = None
    # context_package / decomposition 均为 JSON 文本，读接口统一反序列化。
    context_package: str | None = Field(default=None, sa_column=Column(Text))
    decomposition: str | None = Field(default=None, sa_column=Column(Text))
    # Phase 1 完成门禁（doc: completion-gate-phase1-spec.md）
    gate_tier: str = "light"
    gate_tier_reason: str = ""
    deviations: list = Field(default_factory=list, sa_column=Column(JSON))
    human_confirmed_at: datetime | None = None
    human_confirmed_by: str = ""
    human_confirm_note: str = ""
    completion_run_id: str = ""
    # M1: 生命周期时间戳 + 计数器
    claimed_at: datetime | None = None
    running_started_at: datetime | None = None
    review_started_at: datetime | None = None
    completed_at: datetime | None = None
    failed_at: datetime | None = None
    cancelled_at: datetime | None = None
    last_transition_at: datetime | None = Field(default=None, index=True)
    block_reason: str = ""
    bounce_count: int = 0
    # 调度方式：True = 仅允许 Agent 主动领取（不进入 dispatcher 自动派单候选）
    # FR-1。默认 False —— 存量任务行为必须与改造前完全一致（硬约束）。
    # 不引入任何抢单状态机：领取仍走既有 claim() 的 CAS。
    grab_mode: bool = False
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class TaskEvent(SQLModel, table=True):
    """M1: 任务生命周期事件日志（task_events）。

    任务当前状态是 task_events 的最新投影。每一次合法转换追加一行。
    不可变，只追加，用于 M5 指标（周期/首次成功/介入次数/Review 等待等）。
    """
    id: int | None = Field(default=None, primary_key=True)
    task_id: str = Field(index=True)
    event_type: str = Field(index=True)  # created/claimed/started/state_changed/stage_changed/completed/bounced/retried/failed/cancelled/reopened
    from_state: str | None = None
    from_stage: str | None = None
    to_state: str | None = None
    to_stage: str | None = None
    actor_type: str | None = None  # user/agent/system
    actor_id: str | None = None
    reason: str = ""
    # Python 属性名 event_metadata → DB 列名 metadata（避开 SQLAlchemy Base.metadata 保留字）
    event_metadata: dict | None = Field(default=None, sa_column=Column("metadata", JSON))
    created_at: datetime = Field(default_factory=_now)

class TaskReview(SQLModel, table=True):
    """任务审阅记录（task_reviews）。每次审阅追加一行，不可变。"""
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    task_id: str = Field(index=True)
    decision: str = Field(index=True)  # approve / reject / comment
    checklist: dict | None = Field(default=None, sa_column=Column(JSON))  # {"功能完整": true, "代码质量": false, ...}
    summary: str = ""                  # 审阅摘要
    comments: str = ""                 # 详细批注/意见
    artifacts: list = Field(default_factory=list, sa_column=Column(JSON))  # 关联文档路径
    reviewer: str = ""                 # 审阅人 (agent name / user / system)
    # server_default="0"：裸 SQL INSERT（如 scripts/migration_approval.py）不写该列时取 0
    reviewer_verified: bool = Field(default=False, sa_column_kwargs={"server_default": "0"})
    verified_run_id: str | None = None  # 验证通过时对应的 run id（审计回溯）
    review_duration_sec: int | None = None  # 从 review_started_at 到本次审阅的秒数
    # Commit-bound Review Receipt：只绑定评审时的代码/规格快照，不代表测试已由服务端执行。
    receipt_version: int | None = None
    receipt_status: str = Field(default="unbound", index=True)
    receipt_reason: str = ""
    target_commit: str | None = None
    base_commit: str | None = None
    spec_fingerprint: str | None = None
    scope_fingerprint: str | None = None
    verification_receipt_id: str | None = None
    review_scope: list = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_now)

class ReadEvidence(SQLModel, table=True):
    """Agent 读取任务文档的 Read Evidence（绑定 run）。

    `taskhub_submit_result` 的前置门控依据：证明「**本次 run** 在产出结果前确实
    获取过规定版本（内容指纹）的规范材料」。绑定 `run_id` 而非 `task_id`——回答的
    是「这次执行读没读」，不是「这个任务以前有没有人读过」。

    一行对应一个 `(run_id, document_kind)`，重复读取原地更新（upsert）。
    见 mio_taskhub/read_evidence.py。
    """
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    task_id: str = Field(index=True)
    run_id: str = Field(index=True)
    agent_name: str = ""
    document_kind: str = Field(index=True)     # spec / api / requirement / plan ...
    document_version: str = ""                 # 内容指纹 "sha256:..."（文件缺失为空）
    requirement_ids: list = Field(default_factory=list, sa_column=Column(JSON))  # requirement 抽到的 FR-n
    read_at: datetime = Field(default_factory=_now)


class RatchetBaseline(SQLModel, table=True):
    """棘轮基线：某任务某 kind 的某指标**历史最好值**（只升不降）。

    见 mio_taskhub/ratchet.py。指标示例：
    - `score`=文档质量分（所有有质量规格的 kind）
    - `test_cases`=`test` 文档「用例清单」表格数据行数（用例只增不减）

    后续推进到受控状态（review/approved/done）时，current < baseline → 阻断；
    current > baseline → 抬高基线（棘轮）。唯一键 (task_id, kind, metric)。
    """
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    task_id: str = Field(index=True)
    kind: str = Field(index=True)
    metric: str = ""
    value: int = 0
    at: datetime = Field(default_factory=_now)
    note: str = ""


class Agent(SQLModel, table=True):
    name: str = Field(primary_key=True)
    agent_type: str = ""
    status: AgentStatus = AgentStatus.OFFLINE
    last_heartbeat: datetime | None = None
    capabilities: str | None = None
    registered_at: datetime = Field(default_factory=_now)

class Run(SQLModel, table=True):
    id: str | None = Field(default=None, primary_key=True)
    task_id: str = Field(index=True)
    agent_name: str
    state: RunState = RunState.CLAIMED
    attempt: int = 1
    checkpoint: str | None = None
    progress: int = 0
    started_at: datetime = Field(default_factory=_now)
    last_heartbeat: datetime | None = None
    finished_at: datetime | None = None
    result: str | None = None
    exit_code: int | None = None
    # 窄门禁（d468e633 FR-11）：本次 run 期间的改动证据。
    # diff_summary = {before: Snapshot摘要, after: Snapshot摘要, changed: bool, reason: str}
    # 未采集为 None（不是 {}）——「没采到」与「采到空」是两种不同状态。
    diff_summary: dict | None = Field(default=None, sa_column=Column(JSON))
    # 标注列表：每项 {code, level, message, at}；level ∈ {block, warn}
    annotations: list = Field(default_factory=list, sa_column=Column(JSON))
    evidence: dict | None = Field(default=None, sa_column=Column(JSON))
    # 本 run 累计被拒次数（窄门禁拒绝不消耗 attempt，达上限才判本次执行失败）
    rejections: int = 0
    # per-run 凭据（F-005 第 2 步，2026-11-11）：claim 时下发明文（仅出现在 claim
    # 响应里一次），这里只存 sha256。heartbeat / submit_result 带 X-Run-Token 比对，
    # 关闭「凭 run_id 冒充他人 agent」的残余缺口。旧 run / 迁移前 run 为 None（宽松兼容）。
    token_hash: str | None = Field(default=None, index=False)

class Subtask(SQLModel, table=True):
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    task_id: str = Field(index=True)
    order: int = 0
    title: str
    status: SubtaskStatus = SubtaskStatus.PENDING

class GitRef(SQLModel, table=True):
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    task_id: str = Field(index=True)
    ref_type: RefType = RefType.BRANCH
    value: str
    note: str = ""

class HistoryEvent(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    task_id: str = Field(index=True)
    type: str
    payload: str | None = None
    at: datetime = Field(default_factory=_now)

class Discussion(SQLModel, table=True):
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    task_id: str = Field(index=True, default="")
    idea_id: str = Field(index=True, default="")
    topic: str
    agent: str = ""
    status: str = "open"
    summary: str = ""
    conclusions: str = ""
    stage: str = "brainstorming"
    # 想法落地闭环 P2 包 C（FR-18）：讨论双模式 + 评审结构 + prompt 快照，全部可空/默认值兼容旧行
    mode: str = "free"                                          # free=自由讨论 / review=结构化评审
    roles: list | None = Field(default=None, sa_column=Column(JSON))            # ["产品","技术","红队",...]
    review: dict | None = Field(default=None, sa_column=Column(JSON))            # 评审关闭五段结构
    prompt_snapshot: dict | None = Field(default=None, sa_column=Column(JSON))   # 创建时 roles+prompt 版本快照
    started_at: datetime = Field(default_factory=_now)
    ended_at: datetime | None = None


class RolePrompt(SQLModel, table=True):
    """Agent 角色 prompt（FR-19）：数据库+缓存，创建评审时按 roles 快照 version。"""
    id: int | None = Field(default=None, primary_key=True)
    role: str = Field(index=True, unique=True)
    prompt: str = ""
    version: int = 1
    updated_at: datetime = Field(default_factory=_now)


class AppConfig(SQLModel, table=True):
    """通用应用配置（FR-20：高风险词表等，key -> JSON value）。"""
    id: int | None = Field(default=None, primary_key=True)
    key: str = Field(index=True, unique=True)
    value: list | None = Field(default=None, sa_column=Column(JSON))
    updated_at: datetime = Field(default_factory=_now)

class DiscussionMessage(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    discussion_id: str = Field(index=True)
    author: str
    role: str = "user"
    content: str
    at: datetime = Field(default_factory=_now)

class Event(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)   # 自增 seq
    type: str
    entity: str = Field(default="", index=True)
    entity_id: str = Field(default="", index=True)
    run_id: str = Field(default="", index=True)                 # 兼容旧字段
    payload: str | None = None
    at: datetime = Field(default_factory=_now)

class IdeaType(str, enum.Enum):
    IDEA = "idea"           # 普通想法
    ADR = "adr"             # 架构决策记录

class IdeaStatus(str, enum.Enum):
    INBOX = "inbox"             # 收集箱：刚生成，不计入闸门
    NEW = "new"                 # 记录中（初筛通过）
    FERMENTING = "fermenting"    # 发酵中
    FORMED = "formed"            # 已成形
    BROKEN_DOWN = "broken_down"  # 已拆解为任务
    ARCHIVED = "archived"
    CANCELLED = "cancelled"
    # ADR 专属状态
    PROPOSED = "proposed"       # ADR 提案
    ACCEPTED = "accepted"       # ADR 已接受
    REJECTED = "rejected"       # ADR 被拒绝
    DEPRECATED = "deprecated"   # ADR 已废弃
    SUPERSEDED = "superseded"   # ADR 被取代

    @classmethod
    def can_advance(cls, src: "IdeaStatus", dst: "IdeaStatus") -> bool:
        if dst == cls.CANCELLED:
            return src not in (cls.ARCHIVED, cls.CANCELLED)
        if dst == cls.ARCHIVED:
            return src not in (cls.ARCHIVED, cls.CANCELLED, cls.BROKEN_DOWN)
        # breakdown 可从任意非终态直接推进
        if dst == cls.BROKEN_DOWN:
            return src not in (cls.ARCHIVED, cls.CANCELLED, cls.BROKEN_DOWN)
        # 回流：拆解任务全部完成后可回到 formed 继续演化（如沉淀为 ADR）
        if src == cls.BROKEN_DOWN and dst == cls.FORMED:
            return True
        # 演化为 ADR：只有 formed 可以演化为 proposed
        if dst == cls.PROPOSED:
            return src == cls.FORMED
        # ADR 状态流转
        if dst == cls.ACCEPTED:
            return src == cls.PROPOSED
        if dst == cls.REJECTED:
            return src == cls.PROPOSED
        if dst == cls.DEPRECATED:
            return src in (cls.PROPOSED, cls.ACCEPTED)
        if dst == cls.SUPERSEDED:
            return src == cls.ACCEPTED
        # 普通 Idea 流转：INBOX -> NEW -> FERMENTING -> FORMED -> BROKEN_DOWN
        progress = [cls.INBOX, cls.NEW, cls.FERMENTING, cls.FORMED, cls.BROKEN_DOWN]
        if src not in progress or dst not in progress:
            return False
        # 只允许推进到下一档（相邻）
        return progress.index(dst) == progress.index(src) + 1

    @classmethod
    def is_adr_status(cls, status: "IdeaStatus") -> bool:
        """判断是否为 ADR 专属状态"""
        return status in (cls.PROPOSED, cls.ACCEPTED, cls.REJECTED, cls.DEPRECATED, cls.SUPERSEDED)

class Idea(SQLModel, table=True):
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    title: str
    description: str = ""
    status: IdeaStatus = IdeaStatus.NEW
    version: int = 1
    project: str = ""
    labels: list = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
    last_reviewed_at: datetime | None = Field(default=None, index=True)
    review_count: int = 0
    # ADR 扩展字段
    idea_type: IdeaType = IdeaType.IDEA
    adr_number: int | None = Field(default=None, index=True)  # ADR 序号（自增，如 ADR-001）
    adr_status: IdeaStatus | None = Field(default=None, index=True)
    superseded_by: str | None = Field(default=None, index=True)  # 被哪个 ADR 取代
    madr_context: str | None = None      # MADR: 背景/上下文
    madr_decision: str | None = None     # MADR: 决策内容
    madr_consequences: str | None = None # MADR: 后果（正面/负面）
    madr_alternatives: list | None = Field(default=None, sa_column=Column(JSON))  # MADR: 备选方案
    adr_file_path: str | None = None     # Git 中的 ADR 文件路径
    # 想法落地闭环 P0 结构化字段（FR-1，字段模型一次定型；旧数据 NULL 兼容）
    goal: str = ""                          # 模板：给【谁】解决【什么问题】，因为【为什么现在】
    success_metric: str = ""                # 模板：【指标】从【现状】到【目标】，在【期限】内
    constraints: str = ""                   # 外部约束：时间/预算/人手/合规底线
    out_of_scope: str = ""                  # 明确不做什么，防范围蔓延
    assumptions: list | None = Field(default=None, sa_column=Column(JSON))  # P0 录入缓存 [{hid,text,status,note}]
    risks: list | None = Field(default=None, sa_column=Column(JSON))        # [{text,level,mitigation}]
    mvp_scope: str = ""                     # MVP 范围
    tags: list | None = Field(default=None, sa_column=Column(JSON))         # ["高风险","合规",...]
    # 想法落地闭环 P1 包 B（FR-11）：Mio 假设 id 引用列表（真源=Mio，只存引用不存分数）
    hypotheses: list | None = Field(default=None, sa_column=Column(JSON))   # ["hyp_id",...]
    # 价值评分（用于闸门加权）：novelty/feasibility/impact ∈ [0,100]，NULL 兼容旧数据
    novelty: int | None = Field(default=None, index=True)
    feasibility: int | None = Field(default=None, index=True)
    impact: int | None = Field(default=None, index=True)

class ChangeType(str, enum.Enum):
    FIELD_CHANGE = "field_change"      # 普通字段变更
    TYPE_EVOLUTION = "type_evolution"  # Idea → ADR 演化
    ADR_ACTION = "adr_action"          # ADR 状态操作（accept/reject/deprecate/supersede）

class IdeaChange(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)  # 自增，供 before_id 游标分页（同 Event.id 模式）
    idea_id: str = Field(index=True)
    version: int                          # 该条变更发生时 idea 的版本号
    created_at: datetime = Field(default_factory=_now)
    diff: dict = Field(default_factory=dict, sa_column=Column(JSON))
    reason: str = ""
    change_type: ChangeType = ChangeType.FIELD_CHANGE

    # diff 结构：{field: {"old": ..., "new": ...}}


class IdeaHistory(SQLModel, table=True):
    """想法完整轨迹：评审/流转/讨论/操作记录。kind ∈ review/status/discussion/operation"""
    id: int | None = Field(default=None, primary_key=True)
    idea_id: str = Field(index=True)
    kind: str                                 # review/status/discussion/operation
    actor: str = ""
    content: str = ""
    reasoning: str | None = None           # 决策摘要（非完整 CoT）
    extra: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 结构化上下文
    at: datetime = Field(default_factory=_now, index=True)


class IdeaUserPref(SQLModel, table=True):
    """想法驾驶舱用户偏好（FR-7：dismiss 服务端存储，条件变化即复活）。"""
    id: int | None = Field(default=None, primary_key=True)
    idea_id: str = Field(index=True)
    user: str = Field(default="local", index=True)
    rule_id: str = Field(index=True)
    dismissed_at: datetime = Field(default_factory=_now)
    condition_snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 结构化布尔位，不存文本


class IdeaAssumptionLink(SQLModel, table=True):
    """假设关联表（P3 FR-28）：idea × hypothesis 的回写状态真源。

    与 `Idea.hypotheses`/`Idea.assumptions` **双写兼容**——读路径零改动，
    本表按 (idea_id, hypothesis_id) 唯一，供复盘/后续按假设反查。
    """
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    idea_id: str = Field(index=True)
    hypothesis_id: str = Field(index=True)
    status: str = "unverified"       # unverified / active / validated / rejected ...
    note: str = ""
    confirmed_by: str = ""
    updated_at: datetime = Field(default_factory=_now)

    __table_args__ = (
        UniqueConstraint("idea_id", "hypothesis_id", name="uq_idea_assumption_link"),
    )


class ScheduledJobActionType(str, enum.Enum):
    CREATE_TASK = "create_task"
    WEBHOOK = "webhook"

class ScheduledJobStatus(str, enum.Enum):
    OK = "ok"
    ERROR = "error"

class ScheduledJob(SQLModel, table=True):
    """独立定时任务：cron 表达式 + 动作（创建任务 / Webhook）。"""
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    name: str = Field(index=True)
    cron_expr: str  # 5-field cron: 分 时 日 月 周
    next_run_at: datetime | None = Field(default=None, index=True)
    action_type: ScheduledJobActionType = ScheduledJobActionType.CREATE_TASK
    action_config: dict = Field(default_factory=dict, sa_column=Column(JSON))
    enabled: bool = True
    max_retries: int = 3
    timeout_seconds: int = 30
    last_run_at: datetime | None = None
    last_status: ScheduledJobStatus | None = None
    last_error: str | None = None
    run_count: int = 0
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)

class ScheduledJobExecution(SQLModel, table=True):
    """定时任务执行日志。"""
    id: int | None = Field(default=None, primary_key=True)
    job_id: str = Field(index=True)
    started_at: datetime = Field(default_factory=_now)
    finished_at: datetime | None = None
    status: str = "ok"  # ok | error | skipped
    result: str | None = None
    error: str | None = None

class OutboxStatus(str, enum.Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    SYNCED = "synced"
    FAILED = "failed"


class OutboxEvent(SQLModel, table=True):
    """领域事件 Outbox：DB 事务写入，异步 Worker 消费投影到 Git 等外部系统"""
    id: int | None = Field(default=None, primary_key=True)
    event_type: str                           # evolve-to-adr, accept, reject, deprecate, supersede
    aggregate_type: str = "idea"              # 聚合类型
    aggregate_id: str = Field(index=True)     # 聚合 ID（idea_id）
    payload: dict = Field(default_factory=dict, sa_column=Column(JSON))  # 事件载荷
    status: OutboxStatus = OutboxStatus.PENDING
    retry_count: int = 0
    max_retries: int = 3
    error: str | None = None
    created_at: datetime = Field(default_factory=_now)
    processed_at: datetime | None = None

# ── TH-01：历史决策闭环（FR-4 / FR-5）────────────────────────────────────
# 两张表都只增不改既有表；create_all 建表，无存量数据迁移。

class RouteDecision(SQLModel, table=True):
    """一次 claim 的路由决策记录（决策记录；不参与排序与门控）。"""
    __tablename__ = "route_decision"
    id: str = Field(primary_key=True)                 # rd-<run_id>
    task_id: str = Field(index=True)
    run_id: str = Field(index=True, unique=True)
    agent: str = ""
    project: str = ""
    query: str = ""
    route_count: int = 0
    top_experience_id: str | None = None
    agent_health_best: str | None = None
    degraded_reason: str | None = None
    at: datetime = Field(default_factory=_now)


class MioOutbox(SQLModel, table=True):
    """runtime 结果写回的投递队列（key 唯一 = 幂等；runtime 侧无幂等）。"""
    __tablename__ = "mio_outbox"
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    key: str = Field(index=True, unique=True)         # run:<run_id>:outcome
    run_id: str = Field(index=True)
    task_id: str = Field(index=True)
    payload: str = ""                                 # JSON 文本（runtime CLI 入参）
    status: str = "pending"                           # pending|sent|failed|dead
    attempts: int = 0
    next_at: datetime = Field(default_factory=_now, index=True)
    last_error: str | None = None
    at: datetime = Field(default_factory=_now)


class ReviewPoint(SQLModel, table=True):
    """研发评审会的评审点（任务 a20f3f9f）。

    由文档结构规则提取产生（origin=rule），LLM 只补 why/risk/suggestion，
    无权删点；人做减法（shortlist）与逐条裁决（六动作）。
    `id` 格式 `RP-{task8}-{seq}`，(task_id, seq) 唯一。
    状态机：candidate → shortlisted → discussing → resolved/rejected/deferred。
    """
    __table_args__ = (UniqueConstraint("task_id", "seq", name="uq_reviewpoint_task_seq"),)

    id: str = Field(primary_key=True)                       # RP-{task8}-{seq}
    task_id: str = Field(index=True)
    seq: int = 0
    meeting_id: str | None = Field(default=None, index=True)
    decision_id: str | None = Field(default=None, index=True)

    source_kind: str = ""                                   # requirement/spec/api/decision
    source_path: str = ""
    source_version: str = ""                                # sha256:...
    source_status: str = ""                                 # 提取时文档状态快照

    kind: str = Field(default="section_gap", index=True)
    section: str = ""
    anchor: str = ""
    claim: str = ""
    quote: str = ""
    why_it_matters: str = ""
    risk_level: str = Field(default="medium", index=True)
    suggested_action: str = ""

    status: str = Field(default="candidate", index=True)
    origin: str = "rule"
    dedup_key: str = Field(default="", index=True)
    cluster_id: str | None = Field(default=None, index=True)
    reject_reason: str | None = None
    annotations: list = Field(default_factory=list, sa_column=Column(JSON))
    reviewer: str | None = None
    decided_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)

    parent_id: str | None = None
    fr_refs: list = Field(default_factory=list, sa_column=Column(JSON))
    tc_refs: list = Field(default_factory=list, sa_column=Column(JSON))
    rule_version: str = ""


class Decision(SQLModel, table=True):
    """决策记录（FR-01，任务 89a90af6）：把「需要人决策的问题」提升为一等公民。

    与 Discussion（对话流）的分工：Discussion 记录过程，Decision 记录结论——
    问题、选项、建议、裁决（choice+rationale）全部结构化，可检索可回溯。
    状态机严格向前：open → resolved / open → superseded，终态不可回退。
    未裁决（open）的决策会进入收件箱 decide 队列（api/inbox.py FR-03）。
    """
    id: str | None = Field(default_factory=_uuid, primary_key=True)
    question: str = Field(index=True)                # 必填：要决策的问题
    context: str = ""                                # 背景：为什么需要决策
    options: list | None = Field(default=None, sa_column=Column(JSON))   # [{label, note}]
    recommendation: str = ""                         # 建议选项 label（登记方给出）
    status: str = Field(default="open", index=True)  # open / resolved / superseded
    choice: str = ""                                 # 裁决结果（resolved 时必填）
    rationale: str = ""                              # 裁决理由（resolved 时必填）
    decider: str = ""                                # 裁决人
    deadline: datetime | None = None              # 可选截止
    task_id: str = Field(default="", index=True)     # 可选关联任务
    successor_id: str = ""                           # superseded 时指向替代决策
    source: str = ""                                 # 登记来源（agent 名 / "user"）
    created_at: datetime = Field(default_factory=_now, index=True)
    resolved_at: datetime | None = None


class ApprovalGapSnapshot(SQLModel, table=True):
    """审批前查漏快照（冷数据，每次查漏含失败都落一条）。

    热数据放在 Task.doc_statuses[kind].gap_review（见 approval_gap.py）；
    本表只做审计/面板历史，不参与任何门控判定。字段严格对应规格 §2.7。
    """
    __tablename__ = "approval_gap_snapshot"

    id: str = Field(default_factory=_uuid_full, primary_key=True)
    task_id: str = Field(index=True)
    kind: str = Field(index=True)
    content_sha: str = ""
    verdict: str = "UNCOVERED"
    items: dict = Field(default_factory=dict, sa_column=Column(JSON))
    trigger: str = "manual"          # status_advance / stage_advance / manual
    actor: str = ""
    forced: bool = False
    created_at: str = Field(default_factory=_iso_now_str, index=True)
