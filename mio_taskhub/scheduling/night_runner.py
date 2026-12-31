"""Night Runner: 按空闲计划窗口自动拉起/回收 agent 进程。

职责边界：
- hub 只负责进程生命周期（spawn/kill），不注入业务逻辑
- agent 命令模板由用户配置（~/.mio_taskhub/night_runner.json）
- 窗口内每 agent 只 spawn 一次；窗口结束终止仍在跑的进程
- 幂等：重启 hub 不重复 spawn（按日期记账）
"""
import json
import logging
import os
import shlex
import shutil
import subprocess
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any

from mio_taskhub.atomic import atomic_write_text

logger = logging.getLogger("night_runner")

CONFIG_PATH = Path(os.path.expanduser("~/.mio_taskhub")) / "night_runner.json"
POLL_INTERVAL = 30  # 秒
DEFAULT_CONFIG = {
    "enabled": False,
    "window_start": "22:00",
    "window_end": "07:00",
    # 每项: {"agent": "opencode", "agent_type": "opencode", "command": "...", "cwd": ""}
    # command 支持 {url} {token} {project} 占位符
    #   {project} = 下方 projects 逗号拼接（空 = 全部项目，适合没有范围限制的场景）
    "agents": [],
    # 空闲执行范围：只领取这些项目的任务；空数组 = 全部项目
    "projects": [],
}

# 2026-11-07 安全修复：nightrun 命令改为 argv 直执（shell=False）+ 可执行白名单。
# 审计发现原实现 `subprocess.Popen(cmd, shell=True)` 配合无鉴权的 /nightrun/config
# 构成任意命令执行（P0-1）。
DEFAULT_ALLOWED_EXECUTABLES = {
    "python", "python.exe", "python3", "python3.exe", "py", "py.exe",
    "node", "node.exe", "npx", "npx.cmd",
    "mio", "mio.cmd", "mio.exe",
    "opencode", "opencode.exe", "pnpm", "pnpm.cmd", "uv", "uv.exe",
}


def allowed_executables() -> set:
    """可执行白名单 = 默认集合 + MIO_NIGHTRUN_ALLOWED_CMDS（逗号分隔）。"""
    extra = os.environ.get("MIO_NIGHTRUN_ALLOWED_CMDS", "")
    names = {s.strip().lower() for s in extra.split(",") if s.strip()}
    return DEFAULT_ALLOWED_EXECUTABLES | names


def split_command(cmd: str) -> list[str]:
    """把命令模板拆成 argv。Windows 下保留引号再剥掉，避免带空格的参数被切开。"""
    try:
        parts = shlex.split(cmd or "", posix=(os.name != "nt"))
    except ValueError as e:
        raise ValueError(f"命令无法解析：{e}") from e
    if os.name == "nt":
        parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] == '"' else p for p in parts]
    return [p for p in parts if p]


def validate_command(cmd: str) -> None:
    """命令白名单校验。不通过抛 ValueError（路由层转 422）。"""
    parts = split_command(cmd)
    if not parts:
        raise ValueError("command 为空")
    exe = os.path.basename(parts[0]).lower()
    if exe not in allowed_executables():
        raise ValueError(
            f"命令 {exe} 不在允许列表内；如确需启用，设 MIO_NIGHTRUN_ALLOWED_CMDS={exe}"
        )


def _hm_to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _now_minutes() -> int:
    n = datetime.now()
    return n.hour * 60 + n.minute


def _in_window(now_min: int, ws: int, we: int) -> bool:
    """跨夜窗口：22:00-07:00 表示 now>=1320 或 now<420"""
    if ws <= we:
        return ws <= now_min < we
    return now_min >= ws or now_min < we


def _diagnose_command(cmd: str, cwd: str | None = None) -> str | None:
    """粗诊断 spawn 命令是否可跑：首 token 可执行是否在 PATH / python 脚本是否存在。

    返回人类可读提示（问题）或 None（看不出问题）。仅做静态检查，不执行命令。
    """
    try:
        parts = shlex.split(cmd) if cmd else []
    except ValueError:
        parts = (cmd or "").split()
    parts = [p.strip('"') for p in parts if p and p.strip('"')]
    if not parts:
        return "命令为空"
    exe = parts[0]
    base = os.path.basename(exe).lower()
    if base.startswith("python") or base == "py":
        # python <script> [args] → 校验脚本是否存在（相对路径按 cwd 解析）
        if len(parts) >= 2 and not parts[1].startswith("-"):
            script = Path(parts[1])
            if not script.is_absolute():
                script = Path(cwd) / script if cwd else Path.cwd() / script
            if not script.is_file():
                return ("脚本不存在：%s —— idle_worker.py 在安装目录下，请把该 agent 的 cwd 设为安装目录"
                        % parts[1])
        return None
    if shutil.which(exe) is None:
        return "命令 %s 未找到 —— 该 CLI 是否已安装并加入 PATH？（如 codex / hermes；opencode 需 CLI 版）" % exe
    return None


def load_config() -> dict:
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            raise ValueError("config must be an object")
        return {**DEFAULT_CONFIG, **cfg}
    except FileNotFoundError:
        return dict(DEFAULT_CONFIG)
    except Exception as e:
        logger.error(f"load_config failed: {e}")
        return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> dict:
    projects = []
    for p in (cfg.get("projects") or []):
        if p is None:
            continue
        s = str(p).strip()
        if s:
            projects.append(s)
    clean: dict[str, Any] = {
        "enabled": bool(cfg.get("enabled", False)),
        "window_start": str(cfg.get("window_start", DEFAULT_CONFIG["window_start"])),
        "window_end": str(cfg.get("window_end", DEFAULT_CONFIG["window_end"])),
        "agents": [a for a in cfg.get("agents", []) if isinstance(a, dict) and a.get("command")],
        "projects": projects,
    }
    # 命令白名单在写入前校验：配置落盘即代表运维意图，不能留到 spawn 时才炸。
    for a in clean["agents"]:
        validate_command(str(a.get("command") or ""))
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(CONFIG_PATH,
                      json.dumps(clean, ensure_ascii=False, indent=2))
    return clean


class NightRunner:
    def __init__(self, poll_interval: float = POLL_INTERVAL):
        self.poll_interval = poll_interval
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._procs: dict[str, subprocess.Popen] = {}   # agent -> 进程
        self._spawned_date: date | None = None          # 今天已 spawn 过
        self._last_status: dict = {}

    # ---- 进程管理 -------------------------------------------------------
    def _spawn(self, agent_cfg: dict) -> dict:
        """拉起一个 agent 进程。返回 {ok, pid?, error?, hint?}（不抛异常）。"""
        import subprocess
        name = agent_cfg.get("agent") or agent_cfg.get("agent_type") or f"agent{len(self._procs)}"
        if name in self._procs and self._procs[name].poll() is None:
            logger.info(f"{name} already running, skip")
            return {"ok": False, "error": "already running", "pid": self._procs[name].pid}
        cmd = agent_cfg["command"]
        url = os.environ.get("MIO_TASKHUB_URL", "http://127.0.0.1:48620")
        token = os.environ.get("MIO_TASKHUB_TOKEN", "")
        # 子进程的 MIO_TASKHUB_URL 须含 API 前缀 `/api/v1`——idle_worker 等客户端以此
        # 拼 `/tasks/claim`；若给裸 hub base（无 /api/v1）会请求到 `/tasks/claim` → 405。
        # {url} 占位（给 agent 提示词）仍用裸 hub base。
        api_url = url.rstrip("/")
        if not api_url.endswith("/api/v1"):
            api_url = api_url + "/api/v1"
        cmd = cmd.replace("{url}", url).replace("{token}", token)
        # {project} = 空闲执行范围（顶层 projects；空 = 全部项目）
        scope = load_config().get("projects") or []
        cmd = cmd.replace("{project}", ",".join(str(p).strip() for p in scope if str(p).strip()))
        cwd = agent_cfg.get("cwd") or None
        hint = _diagnose_command(cmd, cwd)
        if hint:
            logger.warning(f"spawn {name} precheck failed: {hint}")
            return {"ok": False, "error": "precheck failed", "hint": hint, "cmd": cmd}
        try:
            validate_command(cmd)
            argv = split_command(cmd)
        except ValueError as e:
            logger.warning(f"spawn {name} rejected: {e}")
            return {"ok": False, "error": "command not allowed", "hint": str(e), "cmd": cmd}
        try:
            # shell=False + argv：不再经过 cmd.exe，命令串里的 `&`/`|`/`%VAR%` 不再被解释。
            proc = subprocess.Popen(argv, shell=False, cwd=cwd,  # noqa: S603
                                    env={**os.environ, "MIO_TASKHUB_URL": api_url},
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._procs[name] = proc
            logger.info(f"spawned {name}: pid={proc.pid}")
            return {"ok": True, "pid": proc.pid, "cmd": cmd}
        except Exception as e:
            logger.error(f"spawn {name} failed: {e}")
            return {"ok": False, "error": str(e),
                    "hint": "命令无法启动（检查命令语法 / 权限 / 工作目录）", "cmd": cmd}

    def _reap_finished(self):
        for name, p in list(self._procs.items()):
            if p.poll() is not None:
                logger.info(f"{name} exited code={p.returncode}")
                del self._procs[name]

    def stop_agents(self):
        for name, p in list(self._procs.items()):
            if p.poll() is None:
                try:
                    p.terminate()
                    logger.info(f"terminated {name}")
                except Exception as e:
                    logger.error(f"terminate {name} failed: {e}")
            del self._procs[name]

    def status(self) -> dict:
        return {
            "running_agents": {n: p.pid for n, p in self._procs.items() if p.poll() is None},
            "spawned_date": self._spawned_date.isoformat() if self._spawned_date else None,
            **self._last_status,
        }

    # ---- 调度逻辑 -------------------------------------------------------
    def tick(self):
        cfg = load_config()
        if not cfg["enabled"]:
            self.stop_agents() if self._procs else None
            self._last_status = {"enabled": False}
            return
        ws = _hm_to_min(cfg["window_start"])
        we = _hm_to_min(cfg["window_end"])
        now = _now_minutes()
        inside = _in_window(now, ws, we)

        self._reap_finished()

        if not inside:
            # 出窗：回收进程、重置记账
            if self._procs:
                self.stop_agents()
            self._spawned_date = None
            self._last_status = {"enabled": True, "in_window": False}
            return

        # 入窗且今天未启动过 → 全量 spawn
        today = date.today()
        if self._spawned_date != today:
            spawned = []
            for a in cfg["agents"]:
                if (self._spawn(a) or {}).get("ok"):
                    spawned.append(a.get("agent") or a.get("agent_type"))
            self._spawned_date = today
            logger.info(f"night shift started: {spawned}")

        self._last_status = {"enabled": True, "in_window": True,
                             "window": f'{cfg["window_start"]}-{cfg["window_end"]}'}

    def _loop(self):
        while not self._stop.wait(self.poll_interval):
            try:
                self.tick()
            except Exception as e:
                logger.error(f"tick error: {e}")

    # ---- 生命周期 -------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="night-runner")
        self._thread.start()
        logger.info("night runner started")

    def shutdown(self):
        self._stop.set()
        self.stop_agents()


class _RunnerState:
    runner: NightRunner | None = None


_runner_state = _RunnerState()


def start_night_runner() -> NightRunner:
    runner = _runner_state.runner
    if runner is None:
        runner = NightRunner()
        _runner_state.runner = runner
    runner.start()
    return runner


def stop_night_runner():
    runner = _runner_state.runner
    if runner:
        runner.shutdown()


def get_runner() -> NightRunner | None:
    return _runner_state.runner
