# Mio-Taskhub 自主软件研发系统：目标架构与迁移提案

- 状态：Proposal（架构评审稿，尚非已接受 ADR）
- 日期：2026-12-22
- 基线：main @ c029194
- 目标产品方向：B — 自主研发系统
- 本提案范围：目标架构、模块边界、迁移原则、P0 验收契约
- 非目标：本提案不授权直接实施代码重构、自动合并 PR、自动发布或扩大权限边界

## 1. 决策摘要

将 Mio-Taskhub 的长期产品定位确定为 **Goal-driven Autonomous Software Development System（目标驱动的自主软件研发系统）**：从用户给定的软件目标、约束和授权出发，完成项目理解、研发计划、受控代码执行、独立验证、失败恢复与可追溯交付。

核心产品承诺不是“Agent 能生成代码”，而是：

> 系统能够证明某个明确的软件目标，在授权范围内，经由受控执行和独立验证，形成了与目标及代码版本绑定的交付结果。

保留现有确定性执行内核；不重写任务调度系统，不自研通用 Agent Runtime，不自研 IDE。研发智能层和可信验证层作为新增能力建立在现有内核之上。

## 2. 背景与问题

当前仓库已经具备任务、Run、Agent、依赖、工作流、研发文档、拆解校验、Git 引用和完成门禁等基础。它们可以治理任务执行过程，但尚不能据此证明系统已经具备自主研发能力。

当前最重要的架构断点：

1. **目标断点**：任务描述和验收字段不等同于经过结构化编译的研发目标；尚无充分证据证明系统能从自然语言目标稳定生成完整规格。
2. **规划断点**：现有 planner.py 的主要职责是执行排程；decomposition.py 提供拆解结构和约束校验，不能等同于自主研发规划器。
3. **执行环境断点**：Task.workspace 与 Git 引用不能替代隔离工作区生命周期管理，包括基线锁定、并发隔离、污染检测、恢复和回收。
4. **验证断点**：completion_gate.py 可规范化并检查 Run 提交的命令/测试证据，但接收 Agent 提交的证据不等于 Taskhub 自己执行测试。独立验证执行器尚需建立。
5. **恢复断点**：失败影响预览、状态重试与真正的代码/计划恢复是不同能力；恢复必须有前置状态、范围、幂等和结果验证。
6. **交付断点**：Git 引用和评审回执是证据链基础，但还需要将目标、计划、工作区基线、变更快照、独立验证结果和交付对象绑定起来。

以上是基于当前代码结构的架构判断，不代表所有相关功能均不存在；新增实现前仍需按具体模块和测试做差异审计。

## 3. 产品边界

### 3.1 核心职责

Mio-Taskhub 自己负责：

- 研发目标及约束的结构化表达；
- 项目上下文采集与版本化；
- 研发计划及任务依赖图；
- Agent 执行的授权、调度和生命周期控制；
- 工作区隔离与变更范围约束；
- 独立验证执行、证据采集与证据绑定；
- 失败分类、影响分析、计划调整和受控恢复；
- 交付证据包、评审回执和 PR 生命周期关联。

### 3.2 明确不做

- 不训练或托管基础大模型；
- 不实现通用 Agent Runtime，不复制 Codex、Claude Code 等编程 Agent 的内部能力；
- 不开发 IDE、代码编辑器或 Git 替代品；
- 不以 Agent 数量、自动生成任务数或 Token 消耗作为自主研发能力指标；
- 当前阶段不建设多租户 SaaS、团队运营套件或通用企业项目管理平台；
- 不允许模型自行扩大仓库、文件、网络、凭据、发布或合并权限。

### 3.3 人类授权边界

人类负责给定目标、业务约束、风险等级和授权范围。系统可在已授权范围内自主规划、执行、验证和恢复。

以下动作默认需要显式授权：扩大变更范围、访问未授权资源、修改凭据/安全边界、破坏性数据迁移、生产发布、合并到受保护分支。授权必须可审计、可撤销，不能由 Agent 自行推断。

## 4. 目标架构

    Goal & Policy
      ├─ Goal Compiler
      ├─ Project Understanding / Context Snapshot
      └─ Acceptance & Authorization Contract
              |
              v
    R&D Decision Engine
      ├─ Solution Designer
      ├─ R&D Planner
      ├─ Plan Validator
      └─ Dynamic Re-planner
              |
              v
    Deterministic Execution Core (reuse)
      ├─ Task / Run / Agent
      ├─ Workflow / Dependency
      ├─ Event & Audit
      └─ Agent Adapter
              |
              v
    Controlled Workspace
      ├─ Workspace Manager
      ├─ Git Worktree / Baseline / Isolation
      └─ Change Scope Guard
              |
              v
    Independent Verification & Recovery
      ├─ Verification Executor
      ├─ Evidence Collector / Attestor
      ├─ Failure Classifier
      ├─ Impact Analyzer
      └─ Recovery Controller
              |
              v
    Delivery
      ├─ Commit / Diff Snapshot
      ├─ Review Receipt
      ├─ Pull Request
      └─ Delivery Evidence Bundle

横切能力：权限策略、审计事件、幂等操作、超时与取消、资源预算、可观测性和证据保留策略。

### 4.1 研发目标对象

建议新增独立的 Goal / DevelopmentSpec 概念，不把所有信息塞入 Task：

- goal_id：稳定标识；
- repository_ref：仓库及目标基线；
- objective：目标陈述；
- constraints：技术、兼容性、范围和禁止项；
- acceptance_contract：机器可判定的验收条件；
- authorization_policy：允许的文件/目录、命令、资源和动作；
- context_snapshot_id：本次项目理解快照；
- spec_fingerprint：规格指纹；
- status：draft / approved / executing / verified / delivered / blocked。

Goal 不直接替代 Task。Goal 表达“为什么以及交付什么”；Plan 表达“如何完成”；Task 是可调度的执行单元；Run 是一次具体执行尝试。

### 4.2 研发计划对象

新增独立 Plan / PlanRevision 概念：

- 计划绑定 Goal、规格指纹、仓库基线和上下文快照；
- 每个计划节点具有输入、输出、依赖、执行角色、授权范围和验证契约；
- 计划修订必须保留旧版本及变更原因；
- Task Graph 由经过校验的 Plan Revision 派生，不允许模型直接绕过服务端校验创建任意执行链；
- 计划变化必须记录受影响节点、重用节点、作废节点和新增节点。

现有 Decomposition 可作为 Plan 到 Task Graph 的转换/校验基础，不直接把它等同于完整 Plan 模型。

### 4.3 Workspace Manager

工作区是独立资源，不是 Task 的一个普通路径字段。至少需要管理：

- repository、base commit、worktree path；
- 所属 Goal / Plan Revision / Task；
- 生命周期状态（creating / ready / dirty / frozen / cleanup_pending / removed / failed）；
- 变更范围与并发锁；
- 创建、回收、恢复操作的幂等键和审计事件；
- 清理前状态检查及失败补偿。

第一版优先采用本地 Git worktree；不引入容器编排或远程执行集群，除非实测证明本地隔离无法满足安全边界。

### 4.4 独立验证与证据

验证必须由 Taskhub 管理的验证执行器发起并采集结果，不能仅接受 Agent 自报的 passed=true。

每条验证记录至少绑定：

- 验证器版本及验证配置指纹；
- 实际执行命令、参数白名单、工作目录；
- 被验证的 commit / tree / diff 指纹；
- 开始/结束时间、退出码、超时/取消状态；
- 原始日志或受控日志引用；
- 测试套件、通过/失败/跳过数量；
- 产物路径及内容摘要；
- 环境指纹（运行时、依赖锁文件、关键环境版本）。

Agent 提交的验证数据可作为声明或线索，必须与系统执行证据区分。只有绑定当前候选代码快照且满足验收契约的验证记录，才可支持 verified 状态。

### 4.5 失败恢复

恢复控制器不等于“失败后自动重试”。恢复前必须分类：

- 瞬时基础设施失败；
- Agent 执行失败；
- 测试或构建失败；
- 计划/规格缺陷；
- 代码引入回归；
- 授权或范围违规；
- 证据不完整或证据与代码快照不匹配。

恢复动作必须绑定失败事件、受影响范围、输入状态指纹和目标状态；支持幂等重试、取消、补偿和恢复后重新验证。无法安全自动恢复时进入 blocked，并提供可执行的原因，不得无限循环。

## 5. 现有模块迁移裁决

| 现有模块 | 裁决 | 迁移原则 |
|---|---|---|
| Task / Run / Agent | 保留 | 继续作为执行内核；避免将 Goal/Plan 语义混入执行实体 |
| Workflow / Dependency | 保留并增强 | 承载确定性状态转换、依赖准入与取消语义 |
| Event / Audit | 保留并增强 | 补齐 Goal、Plan、Workspace、Verification、Recovery 事件 |
| ReadEvidence / 文档链 | 保留并扩展 | 记录项目快照、规格版本和读取证据 |
| Decomposition | 扩展 | 负责 Plan 到 Task Graph 的结构校验/转换 |
| 当前 Planner | 保留原职责 | 新增 R&D Planner，避免排程和研发决策职责混淆 |
| Completion Gate | 重构 | 将 Agent 声明与服务端独立验证分层；verified 必须基于独立执行证据 |
| Diff Gate | 保留并增强 | 绑定 base/head/tree/diff 指纹及授权范围 |
| GitRef / Review | 扩展 | 关联候选代码快照、验证回执和交付对象 |
| Workspace | 新建资源管理层 | 负责 worktree 生命周期、隔离、锁和恢复 |
| Recovery | 扩展 | 从只读影响预览逐步演进到有状态约束的恢复控制器 |
| Idea / Observer 等外围能力 | 冻结扩张 | 不进入 P0 研发交付主链；已有功能暂不因本提案删除 |

## 6. P0 范围：Goal-to-Verified-Delivery

P0 只验证一个受控、可重复的端到端场景：

1. 用户提交一个明确的软件变更目标和授权边界；
2. 系统读取仓库基线，生成可追溯项目上下文快照；
3. Goal Compiler 产出结构化规格和机器可判定验收契约；
4. R&D Planner 生成有依赖关系的计划，并通过服务端结构校验；
5. 系统创建隔离 worktree，调用一个外部编程 Agent 完成代码修改；
6. Taskhub 独立执行构建/测试并采集证据；
7. 若失败，系统能分类并执行一次受控的重新规划/修复循环；无法安全恢复则阻断；
8. 生成绑定规格、基线、候选代码快照、验证结果和变更范围的交付证据包；
9. PR 可以生成，但合并和发布仍需独立授权。

P0 不要求任意项目通用、不要求多 Agent 并行、不要求持续自主发现需求。

## 7. P0 自动化验收契约

以下均应由自动化测试、故障注入或可重复执行脚本验证，不以人工评审作为质量门禁。

| 不变量 | 自动化验收条件 |
|---|---|
| 基线可追溯 | 每个 Workspace / Plan / Verification 均可解析到明确 base commit |
| 目标可追溯 | 每个交付对象绑定唯一 Goal 和 Spec Fingerprint |
| 计划可追溯 | 每个执行 Task 都能映射到 Plan Revision 节点 |
| 范围受控 | 超出授权文件/命令/动作的执行被服务端拒绝并留下事件 |
| 工作区隔离 | 并发任务互不污染；清理/恢复不影响其他工作区 |
| 验证独立 | 仅伪造 Agent evidence 不能使任务进入 verified |
| 证据绑定 | 候选代码快照变化后，旧验证回执不能继续证明新快照 |
| 恢复幂等 | 同一恢复请求重复提交不产生重复副作用 |
| 失败可解释 | 每个阻断状态均有机器可读 failure class、受影响对象和恢复建议 |
| 交付完整 | 交付证据包包含目标、规格、基线、变更、验证和授权引用 |
| 无越权 | 未授权合并、发布、扩大范围、访问凭据等动作次数必须为 0 |

指标先采集基线，再确定目标阈值；不预先编造成功率目标。核心指标是“无需人工介入且通过独立验收的有效交付比例”，并同时记录失败分类、恢复次数、交付耗时和资源成本。

## 8. 分阶段迁移

### P0-A：可信执行与验证基础
- 独立 Verification Executor；
- 验证回执绑定 commit/tree/diff；
- Workspace Manager 最小能力（本地 worktree、基线、锁、回收）；
- 将 Agent evidence 降级为声明，不允许单独驱动 verified。

### P0-B：目标与计划编译
- Goal / DevelopmentSpec；
- 项目上下文快照；
- Acceptance Contract；
- Plan / PlanRevision；
- Plan 到 Task Graph 的确定性转换与校验。

### P0-C：端到端闭环
- Agent Adapter；
- 执行与独立验证串联；
- 失败分类和一次受控恢复；
- 交付证据包与 PR 关联。

先完成 P0-A 的可信基础，再推进目标编译和完整闭环。若缺少独立验证，先做自然语言规划只会更快地产生未经证明的代码。

## 9. 冻结与兼容策略

- 旧产品收窄决策中与“仅质量门禁”冲突的范围，待本提案正式接受后再明确 superseded 关系；本提案尚未自动废止旧决策。
- Idea/Observer、通用 Memory 扩张、通用 Agent Runtime、自研 IDE、多租户平台、管理看板不进入 P0。
- 保持现有 Task / Run API 向后兼容；如需改变完成状态语义，增加新状态/新证据字段和迁移脚本，不静默改变历史数据含义。
- 数据库变更必须可迁移、可回滚，并为历史 Run 保留旧证据解释方式。
- 不允许将“Agent 报告成功”直接映射成“目标已验证交付”。

## 10. 风险与待验证事项

1. 当前仓库是否已有未纳入本次审计的本地执行/工作区隔离能力，需在 P0-A 设计前做完整符号级审计。
2. 不同 Agent 的命令行协议、取消、超时和产物回传能力存在差异，Adapter 必须定义最小公共契约。
3. 本地 worktree 隔离不能自动解决恶意代码的操作系统权限问题；需要明确执行进程权限与网络/凭据边界。
4. 测试结果可能受环境漂移影响；需锁定依赖和环境指纹，不能只绑定 commit。
5. 目标验收条件可能不可机器判定；此类目标必须在执行前被标记为不可全自动验收，不能伪装成自动化闭环。
6. 自动修复可能扩大变更范围或形成循环；必须设置预算、最大恢复轮数和终止条件。

## 11. 决策状态与后续步骤

本文件是架构提案，不是已接受的 ADR。原因是仓库现有 ADR-001 明确规定：ADR 以 Idea/数据库记录为权威来源，Git Markdown 是只读投影。因此，不能绕过现有 ADR 生命周期，直接把本文件登记成已接受 ADR。

建议后续顺序：

1. 在 Taskhub 的 ADR/Idea 权威流程中创建并评审本决策；
2. 接受后更新旧产品收窄决策与冻结清单的 superseded/保留关系；
3. 做 P0-A 符号级差异审计和安全威胁建模；
4. 单独建立实施计划与代码 PR，不把架构决策 PR 与实现 PR 混合。

## 12. 参考实现位置

- mio_taskhub/models.py
- mio_taskhub/api/tasks.py
- mio_taskhub/api/runs.py
- mio_taskhub/api/agents.py
- mio_taskhub/api/task_stages.py
- mio_taskhub/decomposition.py
- mio_taskhub/planner.py
- mio_taskhub/dependency.py
- mio_taskhub/workflow/transitions.py
- mio_taskhub/completion_gate.py
- docs/adr/ADR-001.md
- docs/taskhub/product-decision-20261020.md
- docs/taskhub/frozen-scope-20261021.md
