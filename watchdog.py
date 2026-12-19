"""MobileWork 进程看护模块 —— 零第三方依赖（仅标准库）。

职责
----
周期探测本机 MobileWork 模型代理端口（默认 7820 起的候选端口）；当端口
不可达时，说明 MobileWork 客户端（MobileWork.exe）已退出或会话通道失效。
此时若发现 MobileWork.exe 进程不存在，则由本模块自动拉起它；若进程存在
但处于卡死（Ghost/未响应）状态或登录态失效，则自动重启，恢复上游链路。

v1.6.0 增强（参考 mobilework-relogin 自动化流程）
-----------------------------------------------
1. 登录态金标准检测：探测 OIDC 心跳端点 {base}/gm/client/ping，区分
   valid（会话有效）/ unauthed（端点可达但未登录）/ unreachable（不可达）。
   端口可通但 unauthed（如 token 过期/单端掉线）视为「会话失效」，联动重启。
2. Ghost/卡死识别：Windows 下查 MobileWork 主窗口是否处于未响应（Ghost）状态；
   进程存在但 GUI 卡死时端口必然不可达，旧逻辑只会干等，现在可自动重启恢复。
3. 自动发现 OIDC 端点：读 %LOCALAPPDATA%\\Programs\\MobileWork\\resources\\
   .env.demo.local 的 OIDC_BASE_URL / CMCC_BASE；也允许显式配置覆盖。
4. 重启节流与轮次上限：每次「自动重启（kill+launch）」计入冷却；连续上限内
   反复失效会停止尝试并告警，避免死循环弹进程（如用户手动退出/密码失效场景）。

设计要点（保留自 v1.5.x）
------------------------
1. 纯标准库：Windows 下用 tasklist / PowerShell 查进程，用 ctypes 读窗口状态，
   subprocess.Popen 启动/结束 exe（独立进程，不随本服务退出）。
2. 探测函数可注入：默认调用 mw_upstream.probe_port；测试时可替换假函数。
3. 优雅降级：任何单点失败均为「告警 + 继续观察」，绝不让看护线程异常退出。

配置项（对应 config.Settings）
------------------------------
- watch_mobilework      : 总开关（默认 True）
- mobilework_exe        : MobileWork.exe 绝对路径
- watch_interval        : 探测间隔秒（默认 10）
- watch_cooldown        : 拉起重试冷却秒（默认 60）
- watch_restart_on_hung : 卡死/会话失效时自动重启（默认 True）
- watch_auth_check      : 启用登录态心跳校验（默认 True）
- watch_oidc_base       : OIDC 心跳端点显式覆盖（默认自动发现）
- watch_max_restarts    : 连续重启轮次上限（默认 3）
- upstream_port         : 显式上游端口（None = 自动 7820..7823）
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import urllib.error
from typing import Callable

DEFAULT_MOBILEWORK_EXE = r"D:\Program Files\MobileWork\MobileWork.exe"
#: 与 mw_upstream 保持一致的候选端口
WATCH_FALLBACK_PORTS: tuple[int, ...] = (7820, 7821, 7822, 7823)
#: 拉起 MobileWork.exe 后，等待代理端口就绪的最长时间（秒）
WATCH_READY_TIMEOUT: float = 90.0
#: 重启/拉起前等待残留 MobileWork 进程退出的最长时间（秒）
#: v1.6.5：进程未退干净就启动新实例，会触发客户端单实例互锁（无窗口、无端口）。
STALE_EXIT_WAIT: float = 10.0

#: v1.6.7：轻量 chat 探测的超时（秒）。用来识别「端口可连但模型通道卡死」的半死状态。
#: 远小于业务 upstream_timeout（默认300s），避免看护线程被一次卡死请求拖垮。
DEEP_PROBE_TIMEOUT: float = 8.0
#: v1.6.7：连续多少次深度探测失败才判定上游「半死」（避免单次抖动误杀健康客户端）。
DEEP_FAIL_THRESHOLD: int = 3

#: OIDC 心跳端点（登录态金标准，与 mobilework-relogin 的 mwctl 一致）
PING_PATH = "/mw2yunxi/rbacmgr/api/gm/client/ping"
#: 运行时可读的环境文件（含 OIDC_BASE_URL / CMCC_BASE）
ENV_FILE_CANDIDATES: tuple[str, ...] = (
    r"%LOCALAPPDATA%\Programs\MobileWork\resources\.env.demo.local",
    r"C:\Program Files\MobileWork\resources\.env.demo.local",
    r"D:\Program Files\MobileWork\resources\.env.demo.local",
)
#: 默认内网网关（端点自动发现失败时的兜底）
DEFAULT_INTRANET = "172.16.251.159:9070"


#: 日志回调：log_level, message
LogSink = Callable[[str, str], None]


def _default_log(level: str, message: str) -> None:
    print(f"[watchdog:{level}] {message}")


def auto_discover_endpoints() -> dict[str, str]:
    """从安装目录 .env.demo.local 自动发现 OIDC / CMCC 基址。

    返回 {"oidc_base": str, "cmcc_base": str}（找不到时为空串）。
    与 mobilework-relogin 的 mwctl.auto_discover_endpoints 逻辑一致。
    """
    result = {"oidc_base": "", "cmcc_base": ""}
    for cand in ENV_FILE_CANDIDATES:
        path = os.path.expandvars(cand)
        if not path or not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            continue
        m = re.search(r"(?m)^OIDC_BASE_URL\s*=\s*(\S+)", content)
        if m:
            result["oidc_base"] = m.group(1).strip().strip('"\'')
        m = re.search(r"(?m)^CMCC_BASE\s*=\s*(\S+)", content)
        if m:
            result["cmcc_base"] = m.group(1).strip().strip('"\'')
        break  # 只读第一个存在的候选
    return result


def ping_auth(base_url: str | None = None, timeout: float = 5.0) -> dict:
    """探测 OIDC 心跳端点，返回登录态（对齐客户端 isTokenExpiredPayload）。

    返回语义：
      - state="valid"       ：HTTP 200 且业务 code 200/0（会话有效）
      - state="unauthed"    ：HTTP 200 且业务 code 401/2（端点可达但未登录/过期）
      - state="unreachable" ：网络/超时/非 2xx（端点不可达）
    """
    if not base_url:
        disc = auto_discover_endpoints()
        base_url = disc["oidc_base"] or disc["cmcc_base"] or f"http://{DEFAULT_INTRANET}"
    url = f"{base_url}{PING_PATH}" if not base_url.endswith(PING_PATH) else base_url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "mobilework-openai-api/watchdog"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(500)
        body = raw.decode("utf-8", "replace")
        try:
            code = json.loads(body).get("code")
        except Exception:  # noqa: BLE001
            code = None
        if resp.status == 200 and code in (None, 200, 0):
            return {"state": "valid", "http": resp.status, "code": code}
        if resp.status == 200 and code in (401, 2):
            return {"state": "unauthed", "http": resp.status, "code": code}
        return {"state": "unreachable", "http": resp.status, "code": code}
    except Exception as exc:  # noqa: BLE001
        return {"state": "unreachable", "error": f"{type(exc).__name__}: {exc}"}


class MobileWorkWatcher:
    """上游看护线程：探测端口/登录态 → 缺失或失效则拉起/重启目标客户端。

    v1.7.1：看护目标可配置（`target_kind`），支持两种客户端：
      - "native"（默认，行为与 v1.6.x 完全一致）：目标为 MobileWork.exe；
      - "host"：目标为自建 MWProxyHost_v0.3.2.exe，拉起时透传宿主自己的参数
        （--autostart --admin-port <adm> --data-dir <dir>），以 ShellExecute 启动，
        深度探活走宿主控制面 /probe，进程/窗口识别按宿主 exe 名与窗口标题。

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
        restart_on_hung: bool = True,
        auth_check: bool = True,
        oidc_base: str | None = None,
        max_restarts: int = 3,
        deep_check: bool = True,
        deep_probe: Callable[[int, float], bool] | None = None,
        deep_fail_threshold: int = DEEP_FAIL_THRESHOLD,
        target_kind: str = "native",
        launch_args: tuple[str, ...] | list[str] | None = None,
        admin_port: int | None = None,
        data_dir: str | None = None,
        window_keywords: tuple[str, ...] | list[str] | None = None,
    ) -> None:
        self.watch = watch
        self.exe_path = exe_path
        #: v1.7.1：看护目标类型（native=原生客户端 / host=自建 MWProxyHost）
        self.target_kind = (target_kind or "native").strip().lower()
        if self.target_kind not in ("native", "host"):
            self.target_kind = "native"
        #: 拉起时透传给目标的参数（host 模式：--autostart --admin-port ... --data-dir ...）
        self.launch_args = tuple(str(a) for a in (launch_args or ()))
        #: host 模式控制面端口（深度探活 /probe 与 /status 用）
        self.admin_port = int(admin_port) if admin_port else None
        #: host 模式数据目录（拉起参数/日志提示用）
        self.data_dir = (os.path.normpath(os.path.expanduser(str(data_dir)))
                         if data_dir else None)
        #: 主窗口标题关键字（host 模式下识别"主窗口存在"）
        self.window_keywords = tuple(window_keywords or ())
        self.interval = max(1.0, float(interval))
        self.cooldown = max(5.0, float(cooldown))
        self.ports = ports or WATCH_FALLBACK_PORTS
        self._probe = probe
        # v1.6.7 / P0：深度判活（真发 chat 请求），识别端口可连但模型通道卡死的半死状态。
        self.deep_check = deep_check
        self._deep_probe = deep_probe
        self.deep_fail_threshold = max(1, int(deep_fail_threshold))
        self._deep_fail_count = 0  # 连续深度探测失败计数（半死需连续 N 次）
        self.on_log = on_log or _default_log
        self.restart_on_hung = restart_on_hung
        self.auth_check = auth_check
        self.oidc_base = oidc_base
        self.max_restarts = max(0, int(max_restarts))
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        #: 最近一次执行拉起/重启的时刻（时间戳），用于冷却防抖
        self._last_launch_ts: float = 0.0
        #: 连续重启计数（成功就绪后清零）
        self._restart_count: int = 0
        #: 启动的 MobileWork 子进程句柄（Popen；可能为 None）
        self._proc: subprocess.Popen[bytes] | None = None

    # ------------------------------------------------------------------
    # v1.7.1：目标客户端描述（日志用）
    # ------------------------------------------------------------------

    @property
    def _target_label(self) -> str:
        """日志/告警里的目标名称：原生客户端或自建宿主。"""
        return "MWProxyHost" if self.target_kind == "host" else "MobileWork"

    def _exe_name(self) -> str:
        """目标 exe 文件名（小写，带 .exe）。"""
        exe_name = self.exe_path.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if not exe_name.endswith(".exe"):
            exe_name += ".exe"
        return exe_name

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
        self._log("info", f"看护线程已启动：监控 {self._target_label} 代理端口 {self.ports}，"
                          f"缺失/失效时自动拉起 {self.exe_path}")
        self._log("info", "增强项：Ghost 卡死自动重启="
                          f"{'开' if self.restart_on_hung else '关'}，"
                          f"登录态心跳校验={'开' if self.auth_check else '关'}，"
                          f"连续重启上限={self.max_restarts}")
        if not self._is_exe_present():
            env_hint = "MW_HOST_EXE" if self.target_kind == "host" else "MOBILEWORK_EXE"
            self._log("warn", f"{self._exe_name()} 不存在：{self.exe_path}（若路径有误请设置 "
                              f"{env_hint} 环境变量）")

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
        reachable_port = self._reachable_port()

        # v1.6.7 / P0：深度判活。端口可达只代表「有 HTTP 服务在听」（404 也算），
        # 上游半死时端口仍可连、但真实 chat 请求会卡死，导致业务全 503。这里在
        # 端口可达时再发一次最小 chat 探测，连续 N 次失败才判定半死，避免抖动误杀。
        half_dead = False
        if reachable_port is not None and self.deep_check:
            # v1.7.1：深度探活按目标类型分派（native=probe_chat；host=控制面 /probe）
            if self._deep_probe_target(reachable_port):
                self._deep_fail_count = 0
            else:
                self._deep_fail_count += 1
                if self._deep_fail_count >= self.deep_fail_threshold:
                    half_dead = True
                else:
                    self._log("info", f"端口可达但模型通道探测失败 "
                                      f"({self._deep_fail_count}/{self.deep_fail_threshold})，继续观察。")

        if reachable_port is not None and not half_dead:
            # 通道健康（或深度探测偶发失败未达阈值）：复位「失效中」的连续计数。
            # 注意：端口恢复即清零（保持既有语义），深度偶发失败不清零重启计数。
            if self._restart_count:
                self._log("info", f"上游已恢复，连续重启计数清零（原 {self._restart_count} 次）。")
                self._restart_count = 0
            return

        if half_dead:
            # 半死：端口在听但模型通道连续探测失败。此时进程/Ghost/窗口都可能「正常」，
            # 旧逻辑会误判健康等待 → 永不重启（本次故障根因）。必须显式作为重启理由。
            reason = (f"端口可达但模型通道卡死：连续 {self._deep_fail_count} 次深度 chat 探测失败"
                      f"（阈值 {self.deep_fail_threshold}）")
            self._log("warn", f"检测到上游半死：{reason}")
            if self._mobilework_running():
                self._maybe_restart(reason)
            else:
                self._maybe_launch()
            return

        # 端口不可达（原有逻辑）：先判断进程是否还在。
        self._log("info", f"检测到 {self._target_label} 代理端口不可达（客户端可能已退出/卡死）。")
        if not self._mobilework_running():
            self._maybe_launch()
            return

        # 进程存在 → 判断是否为「卡死/会话失效」而非健康等待
        reason = self._diagnose_dead()
        # v1.6.4：进程存在但无任何可见窗口（Electron 崩溃后子进程残留）也是失效，
        # 旧逻辑会误判「健康等待」→ 永不拉起主进程，表现为「无法启动」。
        if not reason:
            wstate = self._window_state()
            if wstate in ("no_window", "install_wizard"):
                reason = ("进程残留但无主窗口" if wstate == "no_window"
                          else "卡在更新/安装向导")
        if reason:
            self._log("warn", f"{self._target_label} 进程存在但判定为失效：{reason}")
            self._maybe_restart(reason)
        else:
            self._log("info", f"{self._exe_name()} 进程仍存在（未卡死、登录态正常），"
                              "等待其通道恢复，不重复拉起。")

    def _diagnose_dead(self) -> str:
        """进程存在但端口不可达时，判断是否属于「需要重启」的失效。

        返回原因字符串（空串 = 健康等待，不做动作）：
          - "窗口未响应(Ghost)"：GUI 卡死，点击无效，端口必然不可达（重启依据）
          - "登录态失效(unauthed)"：仅当 watch_auth_check 且能确认会话凭证
            过期时；当前看护无法安全读取客户端 token，不带 token 的心跳对
            正常登录的客户端也返回 401（=unauthed），因此该判定默认只告警、
            不触发重启，避免误杀健康客户端。若配置显式 oidc_base 且能拿到
            token（预留接口），方可作为重启依据。
        """
        if self.restart_on_hung and self._mobilework_hung():
            return "窗口未响应(Ghost)"
        if self.auth_check:
            st = self._auth_state()
            if st == "unauthed":
                # 不带 token 时正常登录端也返回 401，无法区分"未登录"与
                # "探测未带凭据"，因此只记录观测，不作为重启依据。
                self._log("info", "心跳端点可探达但返回未登录(code 401)；"
                                  "无凭据探测无法区分会话状态，仅记录，不触发重启。")
            elif st == "unreachable":
                self._log("info", "心跳端点不可达（网络抖动或服务异常），继续观察。")
        return ""

    # ------------------------------------------------------------------
    # 探测与动作
    # ------------------------------------------------------------------

    def _candidate_ports(self) -> tuple[int, ...]:
        """探测端口 = 配置的候选端口 + 端口文件动态端口（去重、保序）。

        v1.6.4：旧逻辑只探测 WATCH_FALLBACK_PORTS（7820-7823）。若 MobileWork
        把模型代理端口写到端口文件且落在候选之外（客户端升级后换端口很容易
        发生），看护会永远误判「端口不可达」→ 反复拉起/重启健康客户端，表现
        为「无法启动」。现与 mw_upstream.discover_endpoint 对齐，把端口文件的
        端口纳入探测，避免这类误判。
        """
        ports: list[int] = list(self.ports)
        try:
            import mw_upstream as upstream
            file_port = upstream._read_port_file()
            if file_port and file_port not in ports:
                ports.append(file_port)
        except Exception:  # noqa: BLE001
            pass
        return tuple(ports)

    def _reachable_port(self) -> int | None:
        """返回第一个「浅层可达」的候选端口（含端口文件动态端口），无则 None。

        浅层判活沿用 probe_port（端口能回 404 也算），仅用于定位活跃端口；
        真正的可用性判定由 _tick 的深度探测完成（v1.6.7 / P0）。
        """
        probe = self._probe or self._default_probe
        for port in self._candidate_ports():
            try:
                if probe(port, 2.0):
                    return port
            except Exception:  # noqa: BLE001
                continue
        return None

    def _upstream_alive(self) -> bool:
        """浅层存活判定：任一候选端口可达即为 True（兼容 _wait_ready_async）。

        注意：主循环 _tick 自 v1.6.7 起不再直接用它判健康，而是叠加深度探测；
        本方法保留供「等待端口就绪」等只需浅层判定的场景与旧测试使用。
        """
        return self._reachable_port() is not None

    def _deep_probe_ok(self, port: int) -> bool:
        """深度判活：对指定端口发一次最小 chat 请求，确认模型通道真正可用。"""
        probe = self._deep_probe or self._default_deep_probe
        try:
            return bool(probe(port, DEEP_PROBE_TIMEOUT))
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _default_probe(port: int, timeout: float) -> bool:
        try:
            import mw_upstream as upstream
            return upstream.probe_port(port, timeout=timeout)
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _default_deep_probe(port: int, timeout: float) -> bool:
        try:
            import mw_upstream as upstream
            return upstream.probe_chat(port, timeout=timeout)
        except Exception:  # noqa: BLE001
            return False

    def _host_deep_probe_ok(self, timeout: float = DEEP_PROBE_TIMEOUT) -> bool:
        """host 模式深度判活：调宿主控制面 POST /probe（真发 chat）。

        宿主 /probe 内部已带 60s 超时，这里把整体 HTTP 超时放宽到 timeout+5；
        返回 {ok: true} 才算模型通道真的可用，其余一律 False（不抛异常）。
        """
        if not self.admin_port:
            return False
        try:
            import json as _json
            import urllib.request as _rq
            req = _rq.Request(
                f"http://127.0.0.1:{self.admin_port}/probe",
                data=_json.dumps({"providerId": "mw-auto", "modelId": "auto"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with _rq.urlopen(req, timeout=max(5.0, timeout + 5.0)) as resp:
                body = _json.loads(resp.read().decode("utf-8", errors="replace"))
            return bool(isinstance(body, dict) and body.get("ok"))
        except Exception:  # noqa: BLE001
            return False

    def _deep_probe_target(self, port: int) -> bool:
        """按目标类型选择深度探活实现（v1.7.1）。

        注入了自定义 deep_probe（测试/特殊环境）时始终优先使用注入实现。
        """
        if self._deep_probe is not None:
            return self._deep_probe_ok(port)
        if self.target_kind == "host":
            return self._host_deep_probe_ok(DEEP_PROBE_TIMEOUT)
        return self._deep_probe_ok(port)

    def _auth_state(self) -> str:
        """登录态心跳探测（金标准）。unreachable 时含错误详情。"""
        base = self.oidc_base or None
        try:
            r = ping_auth(base_url=base)
        except Exception as exc:  # noqa: BLE001
            self._log("debug", f"登录态探测异常：{type(exc).__name__}: {exc}")
            return "unreachable"
        return r.get("state", "unreachable")

    def _mobilework_pids(self) -> set[int]:
        """返回所有目标进程（MobileWork.exe 或 MWProxyHost*.exe）的 PID 集合（v1.6.4 / v1.7.1）。

        Ghost 判定必须按 PID 归属，否则任意第三方程序的「未响应」窗口都会被
        误判为 MobileWork 卡死 → 误杀健康客户端。用 tasklist /FO CSV 拿 PID。
        """
        exe_name = self._exe_name()
        pids: set[int] = set()
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {exe_name}",
                 "/FO", "CSV", "/NH"],
                capture_output=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            raw = (out.stdout or b"") + (out.stderr or b"")
            text = raw.decode("gbk", errors="replace")
            for line in text.splitlines():
                # CSV: "MobileWork.exe","32548","Console","1","588,008 K"
                m = re.search(r'"' + re.escape(exe_name) + r'",\s*"(\d+)"',
                              line, re.IGNORECASE)
                if m:
                    pids.add(int(m.group(1)))
        except Exception:  # noqa: BLE001
            pass
        return pids

    def _mobilework_hung(self) -> bool:
        """检测 MobileWork 主窗口是否未响应（Ghost）。

        v1.6.4 修复：只认「窗口 PID 属于 MobileWork 进程集合」的 Ghost 窗口。
        旧实现仅按标题关键字匹配，会把任何程序的「未响应」窗口误判为 MobileWork
        卡死。若拿不到 PID 集合，保守返回 False（健康等待，由端口+冷却兜底）。

        参考 mwctl.py 的 scan 逻辑：Ghost 窗口 class=Ghost、标题含「未响应」，
        且其 PID 与 MobileWork 主进程 PID 一致。
        """
        pids = self._mobilework_pids()
        if not pids:
            return False
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            EnumWindows = user32.EnumWindows
            EnumWindowsProc = ctypes.WINFUNCTYPE(
                ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
            GetWindowThreadProcessId = user32.GetWindowThreadProcessId
            GetClassNameW = user32.GetClassNameW
            GetWindowTextW = user32.GetWindowTextW
            IsWindowVisible = user32.IsWindowVisible

            found: list[bool] = [False]

            def _cb(hwnd: int, _lparam: int) -> bool:
                pid = wintypes.DWORD()
                GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                # 关键：Ghost 窗口必须归属 MobileWork 进程
                if pid.value not in pids:
                    return True
                cls = ctypes.create_unicode_buffer(64)
                GetClassNameW(hwnd, cls, 64)
                if cls.value != "Ghost":
                    return True
                if not IsWindowVisible(hwnd):
                    return True
                title = ctypes.create_unicode_buffer(256)
                GetWindowTextW(hwnd, title, 256)
                keywords = ("未响应", "Not Responding", *self._window_title_keys())
                if any(k in title.value for k in keywords):
                    found[0] = True
                    return False
                return True

            proc = EnumWindowsProc(_cb)
            EnumWindows(proc, 0)
            return found[0]
        except Exception:  # noqa: BLE001
            return False

    def _window_title_keys(self) -> tuple[str, ...]:
        """识别"主窗口"的标题关键字（host 模式使用宿主窗口标题，可配置）。"""
        if self.window_keywords:
            return self.window_keywords
        if self.target_kind == "host":
            return ("模型签名代理宿主", "MWProxyHost", "ProxyHost")
        return ("MobileWork",)

    def _is_exe_present(self) -> bool:
        if not self.exe_path:
            return False
        return bool(shutil.which(self.exe_path) or __import__("os").path.exists(self.exe_path))

    def _mobilework_running(self) -> bool:
        """检测目标 exe 是否已有进程在运行（tasklist 精确匹配）。"""
        exe_name = self._exe_name()
        if shutil.which("tasklist"):
            try:
                out = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {exe_name}"],
                    capture_output=True, timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                # Windows 中文环境 tasklist 输出为 GBK/cp936，text=True 用
                # utf-8 解码会抛 UnicodeDecodeError 导致误判"进程不存在"，
                # 必须按二进制解码并容错。
                raw = (out.stdout or b"") + (out.stderr or b"")
                text = raw.decode("gbk", errors="replace").lower()
                # tasklist 标题行与"信息: 没有运行的任务"之外的匹配行即存在
                return exe_name in text
            except Exception:  # noqa: BLE001
                pass
        # 兜底：PowerShell Get-Process
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"Get-Process -Name '{exe_name[:-4]}' -ErrorAction SilentlyContinue"],
                capture_output=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            raw = (out.stdout or b"") + (out.stderr or b"")
            return bool(raw.decode("utf-8", errors="replace").strip())
        except Exception:  # noqa: BLE001
            return False

    def _maybe_launch(self) -> None:
        with self._lock:
            if not self._cooldown_ok():
                return
            if not self._is_exe_present():
                self._log("warn", f"{self._exe_name()} 不存在（{self.exe_path}），无法自动拉起。")
                return
            if not self._cleanup_before_launch():
                return
            try:
                self._log("info", f"自动拉起 {self._exe_name()}：{self.exe_path}")
                self._launch_process()
                self._last_launch_ts = time.time()
                self._log("info", f"已发起拉起，等待 {self._target_label} 代理端口就绪…")
                self._wait_ready_async()
            except Exception as exc:  # noqa: BLE001
                self._log("error", f"拉起 {self._exe_name()} 失败：{type(exc).__name__}: {exc}")

    def _maybe_restart(self, reason: str) -> None:
        """进程卡死/会话失效时自动重启（kill + launch），带轮次上限与冷却。"""
        with self._lock:
            if not self._cooldown_ok():
                return
            if self._restart_count >= self.max_restarts:
                self._log("error", f"连续重启已达上限（{self.max_restarts} 次），停止自动重启；"
                                   f"请手动处理 {self._target_label} 客户端（{reason}）。")
                return
            try:
                self._restart_count += 1
                self._log("warn", f"[{self._restart_count}/{self.max_restarts}] "
                                  f"自动重启 {self._target_label}（原因：{reason}）。")
                self._restart_process()
                self._last_launch_ts = time.time()
                self._log("info", f"已发起重启，等待 {self._target_label} 代理端口就绪…")
                self._wait_ready_async()
            except Exception as exc:  # noqa: BLE001
                self._log("error", f"重启 {self._target_label} 失败：{type(exc).__name__}: {exc}")

    def _cooldown_ok(self) -> bool:
        now = time.time()
        if now - self._last_launch_ts < self.cooldown:
            self._log("info", "处于拉起重试冷却期，本轮跳过。")
            return False
        return True

    def _wait_processes_gone(self, timeout: float = STALE_EXIT_WAIT) -> bool:
        """等待所有 MobileWork.exe 进程真正退出（v1.6.5）。

        仅调用 taskkill 后固定 sleep 1 秒并不可靠：Electron 的子进程/单实例锁
        可能晚于 1 秒释放，此时新实例会进入「等待旧窗口」互锁，永远不出主窗口。
        """
        deadline = time.time() + max(0.0, timeout)
        while time.time() < deadline:
            if not self._mobilework_pids():
                return True
            self._stop_evt.wait(0.5)
        return not self._mobilework_pids()

    def _cleanup_before_launch(self) -> bool:
        """拉起前清理残留实例与陈旧的 Electron 锁（v1.6.5）。

        只在确认没有 MobileWork 进程时做启动，避免新实例与旧实例互锁。
        返回 False 表示本轮放弃拉起（等下一轮冷却后再试）。
        """
        pids = self._mobilework_pids()
        if pids:
            self._log("warn", f"启动前发现 {len(pids)} 个残留 {self._target_label} 进程，先清理。")
            exe_name = self._exe_name()
            try:
                subprocess.run(
                    ["taskkill", "/F", "/IM", exe_name],
                    capture_output=True, text=True, timeout=15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as exc:  # noqa: BLE001
                self._log("warn", f"清理残留进程异常：{type(exc).__name__}: {exc}")
            if not self._wait_processes_gone():
                self._log("error", f"残留 {self._target_label} 进程未能退出，放弃本轮拉起，"
                                   "避免多实例互锁导致主窗口永不出现。")
                return False
        # 进程全部退出后清理 Electron 单实例锁文件（0 字节，仅为互斥标记）
        # native 模式清 ~/.mobilework/electron/lockfile；host 模式清宿主数据目录下的同名锁。
        lock_dirs = [os.path.join(os.path.expanduser("~"), ".mobilework", "electron")]
        if self.target_kind == "host" and self.data_dir:
            lock_dirs.append(os.path.join(os.path.expanduser(self.data_dir), "electron"))
        for lock_dir in lock_dirs:
            lock = os.path.join(lock_dir, "lockfile")
            try:
                if os.path.isfile(lock):
                    os.remove(lock)
                    self._log("info", "已清理陈旧的单实例锁文件。")
            except OSError as exc:  # noqa: BLE001
                self._log("warn", f"清理单实例锁失败（忽略）：{exc}")
        return True

    def _shutdown_orphan_host_core(self) -> None:
        """host 模式拉起前：清理"GUI 已退出但 Node 核心还在听端口"的孤儿核心。

        v1.7.1：MWProxyHost 由 GUI 进程 + 内部 Node 核心两部分组成；taskkill 只杀
        GUI exe（mwproxyhost_*.exe）时，Node 核心可能残留在 7821/3031 上，新 GUI
        会因端口占用降级或失败。这里在拉起前向控制面发 POST /shutdown（原模块
        的优雅退出接口），等控制面关闭再启动，避免新旧核心抢端口。
        """
        if self.target_kind != "host" or not self.admin_port:
            return
        try:
            import json as _json
            import urllib.request as _rq
            req = _rq.Request(
                f"http://127.0.0.1:{self.admin_port}/shutdown",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with _rq.urlopen(req, timeout=2.0) as resp:
                resp.read(200)
        except Exception:  # noqa: BLE001
            return  # 控制面不可达 = 没有孤儿核心，直接拉起即可
        deadline = time.time() + 6.0
        while time.time() < deadline:
            try:
                with _rq.urlopen(
                        f"http://127.0.0.1:{self.admin_port}/health", timeout=1.0):
                    pass
            except Exception:  # noqa: BLE001
                self._log("info", "已清理残留的宿主 Node 核心（控制面已关闭）。")
                return
            self._stop_evt.wait(0.4)
        self._log("warn", "残留的宿主 Node 核心未在 6s 内退出，继续拉起（可能降级临时端口）。")

    def _launch_command_line(self) -> str:
        """目标启动命令行（不含 exe 本身），供 ShellExecute 参数传递。

        v1.7.1：host 模式需要把 --autostart --admin-port <adm> --data-dir <dir>
        原样传给 MWProxyHost，缺了 --data-dir 会把数据写到默认 HOME；
        native 模式没有这些参数（与原行为一致）。
        """
        if not self.launch_args:
            return ""
        import subprocess as _sp
        return _sp.list2cmdline(list(self.launch_args))

    def _launch_process(self) -> None:
        """实际启动目标客户端（独立进程，不随本服务退出）。

        v1.6.5：Windows 改用 ShellExecute（explorer.exe 转交）启动，与用户双击
        行为一致；旧版 DETACHED_PROCESS/CREATE_NEW_PROCESS_GROUP + 继承 PyInstaller
        环境变量的方式会让 Electron 卡在启动链、只留后台进程不出主窗口。
        v1.7.1：host 模式带参数时改用 ShellExecuteW（explorer.exe 不转折参数，
        会把 --autostart/--data-dir 等丢掉），参数原样透传；无参数时仍走
        explorer 路径（native 行为不变）。失败回退普通 Popen（不使用 DETACHED）。
        """
        exe_dir = os.path.dirname(self.exe_path) or None
        cmdline = self._launch_command_line()
        self._shutdown_orphan_host_core()
        if os.name == "nt":
            try:
                if cmdline:
                    # ShellExecuteW：lpFile=exe，lpParameters=参数串（已按 cmdline 规则加引号）
                    import ctypes
                    rc = ctypes.windll.shell32.ShellExecuteW(
                        None, "open", self.exe_path, cmdline, exe_dir, 1)
                    if rc and int(rc) > 32:
                        self._log("info", f"ShellExecute 启动 {self._target_label} 成功"
                                           f"（参数：{cmdline}）。")
                        return
                    self._log("warn", f"ShellExecute 启动失败（rc={rc}），回退普通启动。")
                else:
                    self._proc = subprocess.Popen(
                        ["explorer.exe", self.exe_path],
                        cwd=exe_dir,
                        close_fds=True,
                    )
                    return
            except Exception as exc:  # noqa: BLE001
                self._log("warn", f"ShellExecute 启动失败，回退普通启动：{exc}")
        flags = 0
        if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            flags |= subprocess.CREATE_NEW_PROCESS_GROUP
        self._proc = subprocess.Popen(
            [self.exe_path, *list(self.launch_args)],
            cwd=exe_dir,
            creationflags=flags,
            close_fds=True,
        )

    def _restart_process(self) -> None:
        """终止现有目标进程并重新拉起（v1.6.5：等进程真正退出；v1.7.1 支持宿主）。"""
        exe_name = self._exe_name()
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", exe_name],
                capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:  # noqa: BLE001
            self._log("warn", f"taskkill 终止 {self._target_label} 异常：{type(exc).__name__}: {exc}")
        if not self._wait_processes_gone():
            raise RuntimeError(f"残留 {self._target_label} 进程未退出，取消重启以避免多实例互锁")
        self._launch_process()

    def _window_state(self) -> str:
        """识别目标启动后停留的界面状态（v1.6.4 / v1.7.1）。

        v1.7.1：host 模式的 MWProxyHost 以 `--autostart` 启动时主窗口是隐藏的
        （只在托盘常驻），不能再把"无可见主窗口"当失效（会陷入反复重启）。
        因此 host 模式仅用「目标进程存在」判断存活（窗口枚举仅供参考，不参与
        重启判定）；native 模式保持原逻辑（Electron 残留子进程无窗口 → 失效）。

        返回：
          - "install_wizard"：更新/安装向导（class=#32770，标题含安装/目标名）
          - "login_page"    ：主窗口存在但停在登录页
          - "main_window"   ：主窗口存在（正常；host 模式含隐藏托盘主窗口）
          - "no_window"     ：无任何可见窗口（进程可能启动失败/已退出）
          - "unknown"       ：无法判定（非 Windows 或探测异常）
        """
        pids = self._mobilework_pids()
        if not pids:
            return "no_window"
        # host 模式：进程存在即视为存活（--autostart 时窗口隐藏，不是失效）
        if self.target_kind == "host":
            return "main_window"
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            EnumWindows = user32.EnumWindows
            EnumWindowsProc = ctypes.WINFUNCTYPE(
                ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
            GetWindowThreadProcessId = user32.GetWindowThreadProcessId
            GetClassNameW = user32.GetClassNameW
            GetWindowTextW = user32.GetWindowTextW
            IsWindowVisible = user32.IsWindowVisible
            title_keys = self._window_title_keys()

            state: list[str] = ["no_window"]

            def _cb(hwnd: int, _lparam: int) -> bool:
                pid = wintypes.DWORD()
                GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value not in pids or not IsWindowVisible(hwnd):
                    return True
                cls = ctypes.create_unicode_buffer(64)
                GetClassNameW(hwnd, cls, 64)
                title = ctypes.create_unicode_buffer(256)
                GetWindowTextW(hwnd, title, 256)
                t = title.value
                # InstallShield 更新向导：class=#32770（标准对话框）
                if cls.value == "#32770" and any(
                        k in t for k in ("安装", "Install", "更新", "Setup", *title_keys)):
                    state[0] = "install_wizard"
                    return False
                # Electron 主窗口 class=Chrome_WidgetWin_*
                if "Chrome_WidgetWin" in cls.value and any(k in t for k in title_keys):
                    state[0] = "main_window"
                    return False
                return True

            EnumWindows(EnumWindowsProc(_cb), 0)
            return state[0]
        except Exception:  # noqa: BLE001
            return "unknown"

    def _wait_ready_async(self) -> None:
        """后台等待上游端口就绪（不影响主循环节奏）。

        v1.6.4：超时时做一次窗口状态诊断，区分「安装向导/登录页/进程退出」，
        给出可操作的提示而非笼统告警——这是「无法启动 MobileWork」最常见的
        根因（Electron 重启后弹更新向导或停在登录页，会话阻断模型通道）。
        """
        def _waiter() -> None:
            deadline = time.time() + WATCH_READY_TIMEOUT
            while not self._stop_evt.is_set() and time.time() < deadline:
                if self._upstream_alive():
                    self._log("info", f"{self._target_label} 代理端口已就绪，上游链路恢复。")
                    return
                self._stop_evt.wait(2.0)
            # 超时：诊断当前界面状态
            if not self._mobilework_running():
                self._log("error", f"等待上游就绪超时，且 {self._target_label} 进程已不存在——"
                                   "启动可能失败，请检查 exe 路径或以手动双击方式确认错误信息。")
                return
            wstate = self._window_state()
            if wstate == "install_wizard":
                self._log("error", "等待上游就绪超时：检测到更新/安装向导窗口。"
                                   f"{self._target_label} 卡在安装流程，模型通道不会启动——"
                                   "请在桌面完成安装向导（看护不会自动点击）。")
            elif wstate == "no_window":
                self._log("error", f"等待上游就绪超时：{self._target_label} 进程存在但无可见窗口，"
                                   "可能启动异常或崩溃残留。建议手动重启客户端。")
            elif wstate == "main_window":
                self._log("warn", "等待上游就绪超时：主窗口已打开但未登录或无会话。"
                                   f"请在 {self._target_label} 完成登录并打开任一会话（模型通道随会话启动）。")
            else:
                self._log("warn", f"等待 {self._target_label} 代理端口就绪超时（状态未知），"
                                   "将在冷却期后再次尝试。")

        threading.Thread(target=_waiter, daemon=True).start()

    def _log(self, level: str, message: str) -> None:
        try:
            self.on_log(level, message)
        except Exception:  # noqa: BLE001
            pass
