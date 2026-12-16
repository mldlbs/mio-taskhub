# 原子写（2026-12-16）

`mio_taskhub/atomic.py` 提供 `atomic_write_bytes/text/json`：

- 同目录临时文件 → write → flush → `os.fsync` → `os.replace`；
- POSIX 创建即 0600（Windows 由用户目录 ACL 保护）；
- 失败清理临时文件，旧文件保持不变；
- 用于状态/配置/文档写入，避免半写文件。

已接入：

| 写入点 | 文件 |
|---|---|
| 更新运行哨兵 | `mio_taskhub/update/runtime.py` |
| 更新偏好 | `mio_taskhub/update/service.py` |
| 夜跑配置 | `mio_taskhub/scheduling/night_runner.py` |
| 夜跑计划 | `mio_taskhub/api/plans.py` |
| 任务文档写入/修订/回滚 | `mio_taskhub/api/task_documents.py` |
| 记忆 JSONL 重写 | `mio_taskhub/memory_store.py` |
| research hub 状态 | `mio_taskhub/mio_runtime.py` |

未覆盖：项目 `workspace` 内用户文档以外的任意文件；二进制大文件；SQLite（由 WAL/事务保证）。
