"""MobileWork 进程看护模块 —— 零第三方依赖（仅标准库）。

职责
----
周期探测本机 MobileWork 模型代理端口（默认 7820 起的候选端口）；当端口
不可达时，说明 MobileWork 客户端（MobileWork.exe）已退出或会话通道失效。
此时若发现 MobileWork.exe 进程不存在，则由本模块自动拉起它，等待其重新
就绪，从而恢复 /v1/chat/completions 的上游链路。

设计要点
--------
1. 纯标准库：Windows 下用 tasklist / PowerShell 查询进程，用 subprocess.Popen
   启动 exe（独立进程，不随本服务退出）。
2. 探测函数可注入：默认调用 mw_upstream.probe_port；测试时可替换为假函数，
   无需真实起端口/起进程即可覆盖三种场景。
3. 冷却防抖：一次「拉起」之后 cooldown 秒内不再重复拉起，避免每次探测
   失败都尝试启动（例如用户手动关掉 MobileWork 时避免反复弹进程）。
4. 优雅降级：MobileWork 路径不存在、启动失败均为「告警 + 继续观察」，
   绝不让看护线程异常退出或干扰主服务。

配置项（对应 config.Settings）
------------------------------
- watch_mobilework : 总开关（默认 True）
- mobilework_exe   : MobileWork.exe 绝对路径（默认 D:/Program Files/...）
- watch_interval   : 探测间隔秒（默认 10）
- watch_cooldown   : 拉起重试冷却秒（默认 60）
- upstream_port    : 显式上游端口（None = 自动 7820/7821/7822/7823）
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from typing import Callable

DEFAULT_MOBILEWORK_EXE = r"D:\Program Files\MobileWork\MobileWork.exe"
#: 与 mw_upstream 保持一致的候选端口
WATCH_FALLBACK_PORTS: tuple[int, ...] = (7820, 7821, 7822, 7823)
#: 拉起 MobileWork.exe 后，等待代理端口就绪的最长时间（秒）
WATCH_READY_TIMEOUT: float = 90.0

#: 日志回调：log_level, message
LogSink = Callable[[str, str], None]


def _default_log(level: str, message: str) -> None:
    print(f"[watchdog:{level}] {message}")


class MobileWorkWatcher:
    """上游看护线程：探测端口 → 缺失则拉起 MobileWork.exe。

    用法：
        watcher = MobileWorkWatcher(settings, on_log=server.log)
        watcher.start()          # daemon 线程，随主进程结束
        ...
        watcher.stop()           # 可选，优雅停止
    """

    def __init__(
        self,
        *,
        watch: bool = True,
        exe_path: str = DEFAULT_MOBILEWORK_EXE,
        interval: float = 10.0,
        cooldown: float = 60.0,
        ports: tuple[int, ...] = WATCH_FALLBACK_PORTS,
        probe: Callable[[int, float], bool] | None = None,
        on_log: LogSink | None = None,
    ) -> None:
        self.watch = watch
        self.exe_path = exe_path
        self.interval = max(1.0, float(interval))
        self.cooldown = max(5.0, float(cooldown))
        self.ports = ports or WATCH_FALLBACK_PORTS
        self._probe = probe
        self.on_log = on_log or _default_log
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        #: 最近一次执行拉起的时刻（时间戳），用于冷却防抖
        self._last_launch_ts: float = 0.0
        #: 启动的 MobileWork 子进程句柄（Popen；可能为 None）
        self._proc: subprocess.Popen[bytes] | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def start(self) -> None:
        if not self.watch:
            self._log("info", "看护已关闭（watch_mobilework=false），不启动看护线程。")
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="mobilework-watchdog", daemon=True
        )
        self._thread.start()
        self._log("info", f"看护线程已启动：监控 MobileWork 代理端口 {self.ports}，"
                          f"缺失时自动拉起 {self.exe_path}")
        if not self._is_exe_present():
            self._log("warn", f"MobileWork.exe 不存在：{self.exe_path}（若路径有误请设置 "
                              f"MOBILEWORK_EXE 环境变量）")

    def stop(self) -> None:
        self._stop_evt.set()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=max(1.0, self.interval + 1.0))
        self._thread = None

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    def _run_loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self._tick()
            except Exception as exc:  # noqa: BLE001
                # 看护线程绝不允许异常退出：任何异常记日志后继续下一轮
                self._log("error", f"看护探测异常：{type(exc).__name__}: {exc}")
            self._stop_evt.wait(self.interval)

    def _tick(self) -> None:
        if not self._upstream_alive():
            self._log("info", "检测到 MobileWork 代理端口不可达（客户端可能已退出）。")
            if self._mobilework_running():
                self._log("info", "但 MobileWork.exe 进程仍存在，等待其通道恢复，不重复拉起。")
            else:
                self._maybe_launch()

    # ------------------------------------------------------------------
    # 探测与动作
    # ------------------------------------------------------------------

    def _upstream_alive(self) -> bool:
        """任一候选端口可达即视为上游存活。"""
        probe = self._probe or self._default_probe
        for port in self.ports:
            try:
                if probe(port, 2.0):
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    @staticmethod
    def _default_probe(port: int, timeout: float) -> bool:
        try:
            import mw_upstream as upstream
            return upstream.probe_port(port, timeout=timeout)
        except Exception:  # noqa: BLE001
            return False

    def _is_exe_present(self) -> bool:
        if not self.exe_path:
            return False
        return bool(shutil.which(self.exe_path) or __import__("os").path.exists(self.exe_path))

    def _mobilework_running(self) -> bool:
        """检测 MobileWork.exe 是否已有进程在运行（tasklist 精确匹配）。"""
        exe_name = self.exe_path.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if not exe_name.endswith(".exe"):
            exe_name += ".exe"
        if shutil.which("tasklist"):
            try:
                out = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {exe_name}"],
                    capture_output=True, text=True, timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                # tasklist 标题行与"信息: 没有运行的任务"之外的匹配行即存在
                return exe_name in (out.stdout or "").lower()
            except Exception:  # noqa: BLE001
                pass
        # 兜底：PowerShell Get-Process
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"Get-Process -Name '{exe_name[:-4]}' -ErrorAction SilentlyContinue"],
                capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return bool((out.stdout or "").strip())
        except Exception:  # noqa: BLE001
            return False

    def _maybe_launch(self) -> None:
        with self._lock:
            now = time.time()
            if now - self._last_launch_ts < self.cooldown:
                self._log("info", "处于拉起重试冷却期，本轮跳过。")
                return
            if not self._is_exe_present():
                self._log("warn", f"MobileWork.exe 不存在（{self.exe_path}），无法自动拉起。")
                return
            try:
                self._log("info", f"自动拉起 MobileWork.exe：{self.exe_path}")
                self._launch_process()
                self._last_launch_ts = time.time()
                # 等待上游就绪（超时后由冷却期兜底，不阻塞本线程太久）
                self._log("info", "已发起拉起，等待 MobileWork 代理端口就绪…")
                self._wait_ready_async()
            except Exception as exc:  # noqa: BLE001
                self._log("error", f"拉起 MobileWork.exe 失败：{type(exc).__name__}: {exc}")

    def _launch_process(self) -> None:
        """实际启动 MobileWork.exe（独立进程，不随本服务退出）。

        独立方法便于测试注入：子类可覆写此方法而不真的起进程。
        """
        flags = 0
        if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            flags |= subprocess.CREATE_NEW_PROCESS_GROUP
        if hasattr(subprocess, "DETACHED_PROCESS"):
            flags |= subprocess.DETACHED_PROCESS
        self._proc = subprocess.Popen(
            [self.exe_path],
            creationflags=flags,
            close_fds=True,
        )

    def _wait_ready_async(self) -> None:
        """后台等待上游端口就绪（不影响主循环节奏）。"""
        def _waiter() -> None:
            deadline = time.time() + WATCH_READY_TIMEOUT
            while not self._stop_evt.is_set() and time.time() < deadline:
                if self._upstream_alive():
                    self._log("info", "MobileWork 代理端口已就绪，上游链路恢复。")
                    return
                self._stop_evt.wait(2.0)
            self._log("warn", "等待 MobileWork 代理端口就绪超时，将在冷却期后再次尝试。")

        threading.Thread(target=_waiter, daemon=True).start()

    def _log(self, level: str, message: str) -> None:
        try:
            self.on_log(level, message)
        except Exception:  # noqa: BLE001
            pass
