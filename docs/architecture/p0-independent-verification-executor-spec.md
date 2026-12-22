# P0-A：独立验证执行器技术规格

- 状态：Implementation Spec（待实现）
- 日期：2026-12-22
- 架构提案：`docs/architecture/autonomous-software-development-system.md`
- 基线：`main` 当前代码结构；实施分支：`docs/autonomous-dev-architecture-adr`
- 范围：在现有 Task / Run / Completion Gate 上增加由 Taskhub 发起、执行、持久化并绑定代码快照的验证能力。
- 非目标：本规格不实现 Goal/Plan、Git Worktree Manager、Agent Adapter、自动修复、自动重试、多 Agent、PR 合并或生产发布。

## 1. 要解决的具体问题

当前 `completion_gate.normalize_evidence()` 会规范化 Run 提交的 `verification.commands/tests`，`has_machine_verification()` 只判断这些声明是否存在；`verification_failed()` 根据声明的退出码/测试结果判定失败。因而当前门禁证明的是“提交的证据字段满足结构要求”，不是“Taskhub 实际执行过测试”。

本阶段只补齐这一处信任缺口：**Agent 的验证声明不能单独使任务通过；必须存在由 Taskhub 验证执行器生成、绑定当前工作区快照的成功记录。**

## 2. P0 运行模型

1. 验证配置由服务端管理，Agent 只能请求执行一个已注册的 profile。
2. profile 包含固定 argv、工作目录规则、超时、输出上限、环境变量白名单和适用仓库/项目；请求方不得提交 shell 字符串、可执行文件路径或任意参数。
3. 执行器只允许在已登记的 Task.workspace 下执行；拒绝空路径、相对路径逃逸、符号链接/解析后越界，以及不存在或非目录的工作区。
4. 执行前采集代码快照指纹；执行后再次采集。验证记录必须绑定前后快照。若快照发生变化，本次结果标记为 `stale`，不能作为候选代码的通过证明。
5. 每个命令使用参数数组启动，禁止 shell；设置超时、输出字节上限、工作目录和最小环境。超时后终止整个子进程组并记录超时结果。
6. 验证执行失败、超时、启动失败、配置缺失、工作区越界、快照变化均为非通过状态；不得降级为“无验证要求”。
7. P0 不声称提供 OS 级沙箱。执行器只运行管理员预先配置的可信命令 profile；在没有容器/低权限账户/系统沙箱之前，不得把不可信仓库脚本视为安全隔离。

## 3. 数据对象与状态

新增独立的验证执行记录（建议模型名 `VerificationExecution`），不把系统执行结果伪装成 Agent 的 `Run.evidence`。

最小字段：
- `id`：稳定唯一 ID；
- `task_id`、可选 `run_id`：关联执行任务与触发它的 Agent Run；
- `profile_id`、`profile_fingerprint`：执行配置及其指纹；
- `workspace_realpath`：解析后的工作区路径；
- `snapshot_before`、`snapshot_after`：验证前后代码快照指纹；
- `status`：`queued/running/passed/failed/timed_out/start_error/stale/cancelled`；
- `started_at`、`finished_at`、`duration_ms`；
- `exit_code`、`stdout_digest`、`stderr_digest`、受限输出摘要；
- `result_digest`：对配置指纹、快照、退出状态、日志摘要和时间信息规范化后计算；
- `failure_code`：机器可读失败原因。

状态只能由服务端执行器推进。Agent 不得创建或更新验证记录状态、退出码、快照指纹或结果摘要。

## 4. 验收与完成门禁

- `passed` 必须同时满足：profile 存在且启用、命令由服务端固定配置、进程正常结束且退出码为 0、未超时/取消、前后快照一致、结果摘要完整。
- 验证记录必须属于同一 Task，且快照必须与当前候选工作区快照相同。
- 工作区内容变化后，旧验证记录自动失效；不能仅凭旧 `passed` 状态继续放行。
- `Run.evidence` 中 Agent 自报的 commands/tests 继续保留为声明性证据，但不计入独立验证。
- `MIO_COMPLETION_GATE=block` 时，要求机器验证的任务必须引用有效的独立验证记录；仅有 Agent evidence 应被拒绝，返回稳定错误码 `gate.independent_verification_missing` 或 `gate.independent_verification_stale`。
- `warn` 模式只记录缺失/失效诊断，不改变现有兼容行为；不得把 warn 模式下的声明证据记录成独立验证通过。
- 历史 Run 不自动补造独立验证记录；旧任务按兼容策略读取，不能把历史声明升级为可信执行证据。

## 5. API / 服务边界

建议新增服务层接口，而不是让 Agent 直接执行任意命令：
- `POST /api/v1/tasks/{task_id}/verification-executions`：服务端按 profile 启动验证；
- `GET /api/v1/tasks/{task_id}/verification-executions/{execution_id}`：查询执行状态和受限结果；
- `GET /api/v1/tasks/{task_id}/verification-status`：计算当前快照是否有有效通过记录。

创建请求只包含 `profile_id` 和可选 `run_id` / 幂等键；不接受 `cmd`、`argv`、`cwd`、`env`、shell 脚本或任意文件路径。若现有鉴权/所有权模型无法保证调用方有权触发指定 Task 的验证，端点必须复用对应授权校验，不能因“本地单用户”假设而裸露执行入口。

## 6. 安全要求

- 不使用 `shell=True`、`os.system` 或拼接命令字符串。
- profile 的可执行文件和参数由管理员配置；解析可执行文件的真实路径并限制在受信任安装位置/允许列表。
- 不继承完整宿主环境；不得将 API token、Run token、数据库凭据等注入子进程。
- 不允许客户端指定环境变量、PATH、工作目录、重定向路径或输出文件位置。
- stdout/stderr 采用有界读取/截断并保留摘要，避免内存耗尽；超时后可靠终止进程树。
- 对并发执行设置每 Task / 全局上限；相同幂等键重复请求返回同一执行记录，不重复启动进程。
- 路径检查不能只用字符串前缀；必须使用解析后的路径关系判断，并明确拒绝符号链接逃逸。
- 审计事件记录发起者、Task、Run、profile 指纹、快照指纹、状态和失败码；不得记录密钥。

## 7. 自动化验收矩阵

| 场景 | 预期 |
|---|---|
| Agent 伪造 `passed=true` / 退出码 0 | 不生成独立验证记录；block 模式拒绝完成 |
| 服务端 profile 正常退出 0，快照不变 | 记录 `passed`，可被完成门禁引用 |
| 命令退出非 0 | `failed`，不能通过 |
| 命令超时 | `timed_out`，进程组终止，不能通过 |
| profile 不存在/禁用 | fail closed，不启动进程 |
| 请求携带任意 cmd/argv/cwd/env | 422 拒绝或忽略并记录；绝不执行 |
| 工作区为空、越界或符号链接逃逸 | 拒绝执行 |
| 验证过程中工作区快照变化 | `stale`，不能通过 |
| 通过后修改任意受跟踪文件 | 查询时旧记录失效 |
| 同一幂等键并发请求 | 仅一个子进程/一条执行记录 |
| 输出超过上限 | 有界截断，服务仍可用 |
| Task A 的验证记录用于 Task B | 拒绝 |
| 验证执行器启动失败/配置损坏 | 失败状态，不得误报通过 |
| 历史 Run 只有声明性 evidence | 不升级为独立验证 |

所有上述场景均由自动化测试和故障注入覆盖，不以人工抽样作为质量门禁。

## 8. 实施切片与依赖

**A1：纯服务层执行器**
- profile schema / 校验；
- 工作区路径约束；
- 安全子进程启动、超时、输出限制；
- 快照指纹；
- 单元测试与故障注入。
- 此切片不接入完成门禁，不改变旧行为。

**A2：持久化与 API**
- 新增 VerificationExecution 表和索引；
- 新增执行/查询 API；
- 幂等键、并发上限、事件审计；
- API 与权限测试。

**A3：完成门禁绑定**
- block 模式只认有效独立验证记录；
- 快照变化后自动失效；
- Agent 声明与系统执行结果分层；
- 兼容旧任务和 warn 模式的回归测试。

**A4：真实仓库端到端**
- 使用一个受控测试仓库和一个固定 profile；
- 验证正常通过、失败、超时、篡改、重复请求和服务重启后的状态一致性；
- CI 自动执行，结果绑定提交 SHA。

## 9. 当前已知限制与未决项

1. 当前 Taskhub 是本地单用户服务，不能据此推导子进程执行具备沙箱隔离；若后续允许不可信 Agent/仓库执行任意脚本，必须先增加 OS 级隔离。
2. 跨平台进程树终止语义不同；Windows 与 POSIX 必须分别实现并分别测试。
3. 工作区快照的定义必须与实际版本控制状态一致。若仅用 Git HEAD 而不包含未提交文件，会漏掉工作区内容变化；P0 指纹必须覆盖 tracked diff、untracked 文件清单及内容摘要，忽略规则需显式版本化。
4. 不能把执行器本身的成功启动视为验证成功；必须检查子进程最终状态和快照一致性。
5. profile 的管理员配置入口暂不在本阶段提供；P0 可先采用受版本控制的服务端静态配置，后续再设计配置管理 API。

## 10. 完成定义

只有当 A1–A4 全部完成、CI 自动化验收通过、端到端结果可从 Task / Run / VerificationExecution / 代码快照完整追溯，才可宣布 P0-A 独立验证执行器完成。创建文档、增加模型或 API、单测通过均不能单独宣称交付完成。


## 11. 代码审计后的实施阻断项（必须先解决）

对当前 `main` 的 `diff_gate.snapshot()` 做了符号级检查，确认它可作为变更检测参考，但**不能直接充当验证器的完整可信快照**：

- 它以 `git status --porcelain` 的变更路径为输入，只为变更文件计算内容指纹；Git ignored 文件不进入该清单。
- 指纹超出上限或读取异常时，现有 diff gate 按其产品策略 fail-open；独立验证不能沿用该放行语义。
- 现有 Run 创建时只记录 diff gate 的 before snapshot；它不是一次完整验证执行记录，也没有 profile/验证器版本、退出状态和日志摘要。

因此 A1 必须提供独立的、fail-closed 的验证快照判定：至少绑定 HEAD、tracked diff、全部 untracked 文件（含 ignored）及内容摘要；采集不完整时状态只能是 `snapshot_error`，不能通过。对 全部 untracked 文件（含 ignored）纳入快照；仅允许服务端可信 profile 显式声明精确的生成物排除路径（如 `.pytest_cache`），排除列表本身进入指纹，且不得排除任何 tracked 文件；超过文件数/体积上限时 fail closed。

第二个阻断项是**工作区并发写入**。当前 Run 的互斥锁只保护同一个 Run 的结果提交，不保护 workspace；diff gate 也会在同工作区存在其他活跃 Run 时跳过判定。验证执行期间若 Agent 仍能改写文件，前后快照相同也不能证明测试期间读取的是同一份代码。因此 A2 必须建立 workspace 级验证租约，并在租约有效期内阻止新 Run claim/其他验证执行进入同一工作区；若现有 claim 流程无法原子地遵守租约，则 A2 不得开放执行 API。

这两项不是可延后优化，而是独立验证可信性的前置条件。


## 12. A1 实施记录（2026-12-22，未验收）

已在独立分支 `feat/p0-independent-verification-a1` 增加：
- `mio_taskhub/verification_executor.py`：工作区快照、服务端可信 profile、参数数组启动、有限输出采集、超时处理、POSIX 子进程组清理、前后快照比对、结果摘要。
- `tests/test_verification_executor.py`：覆盖 tracked/untracked/deleted/ignored 文件、profile 生成物排除、Git index 状态、文件权限、符号链接与恶意路径、正常退出、非零退出、超时、输出上限、执行期间工作区变化和 POSIX 孤儿子进程清理。
- Draft PR：#8（尚未合并）。

**验证状态：未通过验收。** GitHub Actions 的初始 CI/E2E 运行是在早期提交上启动的；后续内容 API 提交没有产生新的 workflow run。因此这些运行不能证明当前分支 HEAD 的最终代码已通过测试。当前也没有本地完整仓库环境可执行 pytest/ruff。

A1 当前限制：
1. 不提供 OS 级沙箱；只允许管理员控制的可信命令 profile。
2. 尚无 workspace lease，无法阻止其他 Run 在验证期间写入；A2 接入前不得向 Agent/API 暴露执行入口。
3. 未持久化验证记录，未接入 Completion Gate；当前结果对象仅是服务层原语。
4. POSIX 子进程组清理已加入；Windows 进程树清理仍依赖 `taskkill /T`，且需在 Windows CI 中验证超时和残留子进程场景。
5. 快照对整个工作区文件数和体积设置硬上限；包含大型 ignored 目录的工作区可能 fail closed，需要后续显式输入策略，不得静默排除文件。

在当前 HEAD 的自动化测试、Ruff 和质量门禁实际通过前，A1 状态保持 `implemented_unverified`，不宣称 P0-A 完成。
