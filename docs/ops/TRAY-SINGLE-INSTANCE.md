# 托盘单实例与第二次启动唤醒（2026-12-16）

`packaging/run_hub.py` supervisor 行为：

- 命名互斥锁 `mio-taskhub-hub-instance-<port>` 仍按端口域化：同端口只允许一个 supervisor。
- supervisor 额外创建 auto-reset 事件 `Local\mio-taskhub-show-instance-<port>`。
- 重复启动且未带 `--hidden`：打开该事件并 `SetEvent`，已有实例的 watcher 被唤醒后调用 `_open_panel()` 置前/复用面板窗口；本次启动直接退出。
- 自启/静默启动带 `--hidden`：不发送唤醒信号，避免开机自启时弹出面板。
- 端口兜底分支（锁获取失败但端口上健康 hub）同样发送唤醒信号。
- 事件为 auto-reset：一次 `SetEvent` 只唤醒一次 watcher，不会空转重复开窗。
- watcher 随托盘线程启动；托盘不可用时不阻塞主流程。
- 退出时关闭事件句柄并释放互斥锁。
