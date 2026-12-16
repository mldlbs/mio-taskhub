# Mio-Taskhub 技术突破研究棘轮

## 目的

把定时研究从“每日发现创新机会”改为“持续验证系统技术竞争力”。研究质量以事实发现、反证能力、决策正确性和可验证能力增量衡量，不以报告数量或创新点数量衡量。

## 与现有架构的关系

仓库已经有 `ScheduledJob`、`ScheduledJobExecution`、`CronEngine` 和 `POST /api/v1/scheduled-jobs`。现有 `create_task` 动作按周期创建普通 Task，再由现有 Agent 调度/领取/执行。本实现不另造调度器，不引入 DBOS/Temporal，也不修改现有执行模型。

本实现只增加研究任务指令、幂等安装脚本和配置测试。它不会自动运行研究，也不会自动修改业务代码、创建 PR 或改变任务状态。真正执行研究仍由已连接的 Agent 完成。

## 默认调度

- Cron：`0 8 * * *`，每天上午 08:00。
- 时区：由 Mio-Taskhub 所在机器的本地时区解释，不是用户手机时区。
- 动作：`create_task`。
- 下游积压保护：`max_pending_tasks=1`，避免未领取的研究任务无限堆积。
- 标签：`research`、`technical-ratchet`、`read-only`。
- 任务阶段：`ready`，由现有 Agent 领取。

可通过 `--cron` 修改表达式。若服务器时区不是预期时区，应指定服务器本地时间对应的 cron。

## 安装

确保 Mio-Taskhub 已启动，且当前用户有创建/更新定时任务的 API 权限。

```bash
python scripts/configure_technical_research_job.py
```

指定地址、鉴权和时间：

```bash
MIO_TASKHUB_TOKEN="<api-token>" python scripts/configure_technical_research_job.py --base-url http://127.0.0.1:48620 --cron "0 8 * * *"
```

预览而不写入：

```bash
python scripts/configure_technical_research_job.py --dry-run
```

脚本按固定名称 `Mio-Taskhub 技术突破研究棘轮` 查找：不存在则创建；恰好一个则更新；存在多个同名任务则失败关闭。重复执行不会创建重复任务。不会删除任务，也不会立即触发执行。

## 运行观测

- 定时任务：`GET /api/v1/scheduled-jobs`
- 执行记录：`GET /api/v1/scheduled-jobs/{job_id}/executions`
- 暂停/恢复：现有 `/{job_id}/pause`、`/{job_id}/resume` API。

定时执行成功只代表创建了研究 Task，不代表 Agent 已执行，更不代表研究结论已验证。必须分别观察定时执行记录、Task/Run 状态和研究交付物。

## 验收标准

1. 首次安装创建一个启用的每日定时任务。
2. 再次安装更新同一任务，不产生第二个同名任务。
3. 同名任务多于一个时拒绝修改。
4. dry-run 不发起 HTTP 写请求。
5. 请求失败时输出 HTTP 状态与响应摘要，不泄漏 token。
6. 研究指令包含事实/推断/假设/未知、场景匹配、反证、决策分类、自动化指标和历史去重要求。
7. 不修改现有 Task/Run 状态机、调度器或执行语义。

研究任务正文见 [technical_research_ratchet_task.md](technical_research_ratchet_task.md)。
