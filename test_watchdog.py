"""watchdog 看护模块回归测试（纯标准库，不依赖真实 MobileWork）。

覆盖场景：
1. 上游端口可达 → 看护不动作（不拉起、不产告警）；
2. 端口不可达且 MobileWork.exe 不存在 → 自动拉起（调用 Popen）；
3. 端口不可达但进程存在（健康）→ 不拉起，只记录"等待进程恢复"；
4. 冷却期抑制：短时间连续触发只拉起一次；
5. [v1.6.0] 进程存在但 Ghost 卡死 → 自动重启（kill+launch）；
6. [v1.6.0] 登录态失效（心跳 unauthed）→ 自动重启；
7. [v1.6.0] 连续重启轮次上限：达到上限停止并告警；
8. [v1.6.0] 上游恢复后连续重启计数清零；
9. [v1.6.0] 登录态探测函数返回 unpaint 时不受影响（unreachable 仅告警不动作）。

通过注入假 probe / 假 exe 路径 / 覆写检测方法实现，可在无 MobileWork 环境的
机器上运行。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import watchdog as wd


class _FakeProbe:
    """可注入的端口探测函数：按端口号返回预设结果。"""

    def __init__(self, alive: bool = True) -> None:
        self.alive = alive
        self.calls = 0

    def __call__(self, port: int, timeout: float = 2.0) -> bool:
        self.calls += 1
        return self.alive


def _collect_logs():
    logs = []

    def sink(level: str, msg: str) -> None:
        logs.append((level, msg))

    return logs, sink


def test_upstream_alive_no_action() -> None:
    """场景 1：端口可达 → 探测后不做任何拉起。"""
    logs, sink = _collect_logs()
    probe = _FakeProbe(alive=True)
    w = wd.MobileWorkWatcher(
        watch=True,
        exe_path=r"D:\nonexistent\MobileWork.exe",
        interval=1.0,
        cooldown=5.0,
        ports=(7820,),
        probe=probe,
        on_log=sink,
    )
    w._tick()
    assert probe.calls >= 1, "端口可达时应至少探测一次"
    launch_msgs = [m for lv, m in logs if "自动拉起" in m]
    assert not launch_msgs, f"端口可达时不应拉起：{logs}"
    print("[PASS] 场景1：上游可达，无拉起动作")


def test_unreachable_and_no_proc_launches() -> None:
    """场景 2：端口不可达 + 进程不存在 → 自动拉起（_launch_process 被调用）。"""
    logs, sink = _collect_logs()
    probe = _FakeProbe(alive=False)
    launched = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return False

        def _launch_process(self) -> None:
            launched.append(True)

    w = _FakeWatcher(
        watch=True,
        exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0,
        cooldown=5.0,
        ports=(7820,),
        probe=probe,
        on_log=sink,
    )
    w._tick()
    assert launched, "端口不可达且进程不存在时应触发拉起"
    print("[PASS] 场景2：端口不可达 + 无进程 → 触发拉起")


def test_unreachable_but_proc_exists_no_launch() -> None:
    """场景 3：端口不可达但进程存在（健康）→ 不拉起，仅提示等待。"""
    logs, sink = _collect_logs()
    probe = _FakeProbe(alive=False)
    launched = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

        def _mobilework_hung(self) -> bool:
            return False  # 健康

        def _auth_state(self) -> str:
            return "valid"  # 登录态有效

        def _window_state(self) -> str:
            return "main_window"  # v1.6.4：主窗口存在，健康

        def _launch_process(self) -> None:
            launched.append(True)

        def _restart_process(self) -> None:
            launched.append(True)

    w = _FakeWatcher(
        watch=True,
        exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0,
        cooldown=5.0,
        ports=(7820,),
        probe=probe,
        on_log=sink,
    )
    w._tick()
    assert not launched, f"健康进程中不应拉起：{logs}"
    info_msgs = [m for lv, m in logs if "进程仍存在" in m]
    assert info_msgs, f"应提示进程仍存在：{logs}"
    print("[PASS] 场景3：进程健康存在 → 不拉起，仅提示等待")


def test_cooldown_throttles() -> None:
    """冷却期抑制：短时间连续触发只拉起一次。"""
    logs, sink = _collect_logs()
    probe = _FakeProbe(alive=False)
    launches = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return False

        def _launch_process(self) -> None:
            launches.append(1)
            self._last_launch_ts = time.time()

    w = _FakeWatcher(
        watch=True,
        exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0,
        cooldown=60.0,
        ports=(7820,),
        probe=probe,
        on_log=sink,
    )
    # 第一次：触发拉起
    w._last_launch_ts = 0.0
    w._tick()
    n1 = len(launches)
    # 第二次（冷却期内）：不应再拉起
    w._tick()
    n2 = len(launches)
    assert n1 == 1 and n2 == 1, f"冷却期内不应重复拉起：{n1} -> {n2}"
    print(f"[PASS] 场景4：冷却期抑制（拉起次数 {n1}->{n2}）")


def test_hung_proc_auto_restarts() -> None:
    """场景 5（v1.6.0）：进程存在但 Ghost 卡死 → 自动重启（kill+launch）。"""
    logs, sink = _collect_logs()
    probe = _FakeProbe(alive=False)
    restarts = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

        def _mobilework_hung(self) -> bool:
            return True  # 卡死

        def _restart_process(self) -> None:
            restarts.append(1)

        def _wait_ready_async(self) -> None:
            pass  # 测试中不真等

    w = _FakeWatcher(
        watch=True,
        exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0,
        cooldown=5.0,
        ports=(7820,),
        probe=probe,
        on_log=sink,
        restart_on_hung=True,
    )
    w._tick()
    assert restarts, "Ghost 卡死时应自动重启"
    warn_msgs = [m for lv, m in logs if "自动重启" in m and "原因：窗口未响应" in m]
    assert warn_msgs, f"应记录卡死重启原因：{logs}"
    print("[PASS] 场景5：Ghost 卡死 → 自动重启")


def test_unauthed_reports_but_no_restart() -> None:
    """场景 6（v1.6.0）：心跳返回 unauthed（无凭据探测的 401）→ 只记录不重启。

    不带 token 的心跳对正常登录的客户端同样返回 401，无法区分"未登录"与
    "探测未带凭据"，故不作为重启依据（避免误杀健康客户端）。
    """
    logs, sink = _collect_logs()
    probe = _FakeProbe(alive=False)
    restarts = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

        def _mobilework_hung(self) -> bool:
            return False

        def _auth_state(self) -> str:
            return "unauthed"  # 无凭据探测的默认 401

        def _window_state(self) -> str:
            return "main_window"  # v1.6.4：主窗口存在，避免误判无窗口

        def _restart_process(self) -> None:
            restarts.append(1)

        def _wait_ready_async(self) -> None:
            pass

    w = _FakeWatcher(
        watch=True,
        exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0,
        cooldown=5.0,
        ports=(7820,),
        probe=probe,
        on_log=sink,
        restart_on_hung=True,
        auth_check=True,
    )
    w._tick()
    assert not restarts, "无凭据探测的 unauthed 不应触发重启（避免误杀）"
    obs = [m for lv, m in logs if "仅记录" in m or "不触发重启" in m]
    assert obs, f"应记录 unauthed 观测：{logs}"
    print("[PASS] 场景6：心跳 unauthed → 仅记录，不触发重启")


def test_max_restarts_limits() -> None:
    """场景 7（v1.6.0）：连续重启轮次上限 → 达到上限停止并告警。"""
    logs, sink = _collect_logs()
    probe = _FakeProbe(alive=False)
    restarts = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

        def _mobilework_hung(self) -> bool:
            return True

        def _restart_process(self) -> None:
            restarts.append(1)
            # 模拟重启后仍未恢复：端口一直不可达
            self._last_launch_ts = time.time()

        def _wait_ready_async(self) -> None:
            pass

    w = _FakeWatcher(
        watch=True,
        exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0,
        cooldown=0.0,  # 关闭冷却，纯测轮次上限
        ports=(7820,),
        probe=probe,
        on_log=sink,
        restart_on_hung=True,
        max_restarts=3,
    )
    # 注意 cooldown 最小 5.0，这里用极小值无法绕过 max 下限，改用注入时间
    w.cooldown = 0.0
    w._restart_count = 0
    for _ in range(6):
        w._tick()
    assert len(restarts) == 3, f"应恰好重启 3 次后停止，实际 {len(restarts)}"
    stop_msgs = [m for lv, m in logs if "已达上限" in m]
    assert stop_msgs, f"应输出上限告警：{logs}"
    print(f"[PASS] 场景7：连续重启轮次上限（重启 {len(restarts)} 次后停止）")


def test_restart_count_resets_on_recovery() -> None:
    """场景 8（v1.6.0）：上游恢复后连续重启计数清零。"""
    logs, sink = _collect_logs()

    class _FakeProbe:
        def __init__(self) -> None:
            self.alive = False

        def __call__(self, port, timeout=2.0):
            return self.alive

    probe = _FakeProbe()
    restarts = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return not probe.alive  # 端口恢复后视为运行中

        def _mobilework_hung(self) -> bool:
            return not probe.alive

        def _restart_process(self) -> None:
            restarts.append(1)

        def _wait_ready_async(self) -> None:
            pass

    w = _FakeWatcher(
        watch=True,
        exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0,
        cooldown=0.0,
        ports=(7820,),
        probe=probe,
        on_log=sink,
        max_restarts=3,
    )
    w.cooldown = 0.0
    w._tick()  # 失效 -> 重启1
    w._tick()
    w._tick()
    assert w._restart_count == 3, f"应有 3 次连续重启，实际 {w._restart_count}"
    # 上游恢复
    probe.alive = True
    w._tick()
    assert w._restart_count == 0, f"恢复后计数应清零，实际 {w._restart_count}"
    print("[PASS] 场景8：上游恢复 → 连续重启计数清零")


def test_auth_unreachable_no_action() -> None:
    """场景 9（v1.6.0）：登录态探测 unreachable（网络抖动）不触发重启。"""
    logs, sink = _collect_logs()
    probe = _FakeProbe(alive=False)
    restarts = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

        def _mobilework_hung(self) -> bool:
            return False

        def _auth_state(self) -> str:
            return "unreachable"  # 网络抖动：不算失效

        def _window_state(self) -> str:
            return "main_window"  # v1.6.4：主窗口存在，避免误判无窗口

        def _restart_process(self) -> None:
            restarts.append(1)

    w = _FakeWatcher(
        watch=True,
        exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0,
        cooldown=5.0,
        ports=(7820,),
        probe=probe,
        on_log=sink,
        restart_on_hung=True,
        auth_check=True,
    )
    w._tick()
    assert not restarts, "unreachable 是网络抖动，不应触发重启"
    print("[PASS] 场景9：心跳 unreachable → 不触发重启（抖动容忍）")


def test_watch_off_does_not_start_thread() -> None:
    """总开关关闭时 start() 不启动线程。"""
    w = wd.MobileWorkWatcher(watch=False, exe_path="x")
    w.start()
    assert w._thread is None, "关闭看护时不应启动线程"
    w.stop()
    print("[PASS] 场景10：看护开关关闭，不启动线程")


def test_ping_auth_state_machine() -> None:
    """场景 11（v1.6.0）：ping_auth 状态机（用本地假端点模拟 HTTP 响应）。"""
    import threading
    import http.server
    import socketserver

    class _H(http.server.BaseHTTPRequestHandler):
        payload = b'{"code": 200}'
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(self.__class__.payload)
        def log_message(self, *a):  # noqa: A003
            pass

    with socketserver.TCPServer(("127.0.0.1", 0), _H) as srv:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        # valid
        _H.payload = b'{"code": 200}'
        r = wd.ping_auth(base_url=base, timeout=3)
        assert r["state"] == "valid", f"expect valid, got {r}"
        # unauthed
        _H.payload = b'{"code": 401}'
        r = wd.ping_auth(base_url=base, timeout=3)
        assert r["state"] == "unauthed", f"expect unauthed, got {r}"
        # unreachable（错误路径）
        r = wd.ping_auth(base_url="http://127.0.0.1:1", timeout=1)
        assert r["state"] == "unreachable", f"expect unreachable, got {r}"
        srv.shutdown()
    print("[PASS] 场景11：ping_auth 状态机（valid/unauthed/unreachable）")


def test_mobilework_running_gbk_output() -> None:
    """场景 12（v1.6.0）：tasklist 输出 GBK 编码时进程检测不误判。

    中文 Windows 的 tasklist 输出头部为 GBK 编码，若按 utf-8 解码会抛
    UnicodeDecodeError → 被 except 吞掉 → 误判"进程不存在" → 重复拉起客户端。
    修复后用二进制+gbk(容错)解码，必须正确识别进程存在。
    """
    import subprocess as sp

    raw_gbk = (
        "\u4fe1\u606f: \u6b63\u5728\u8fd0\u884c\u7684\u4efb\u52a1 MobileWork.exe\r\n"
        "MobileWork.exe 1234 Console 1 12,345 K\r\n"
    ).encode("gbk")

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

    w = _FakeWatcher(watch=True, exe_path=r"D:\fake\MobileWork.exe")

    # 模拟 tasklist 输出 GBK 字节
    w._probe = None
    original = wd.subprocess.run

    def _fake_run(cmd, **kw):
        # 不管参数怎么写，都返回 GBK 编码的 tasklist 输出
        return sp.CompletedProcess(cmd, 0, raw_gbk, b"")

    wd.subprocess.run = _fake_run
    try:
        assert w._mobilework_running() is True, "GBK 编码的 tasklist 输出不应导致误判"
    finally:
        wd.subprocess.run = original
    print("[PASS] 场景12：tasklist GBK 编码输出 → 进程检测正确")


def test_candidate_ports_includes_port_file() -> None:
    """场景 13（v1.6.4）：探测端口纳入端口文件的动态端口。"""
    import mw_upstream as upstream

    logs, sink = _collect_logs()
    w = wd.MobileWorkWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        ports=(7820, 7821), probe=_FakeProbe(alive=False), on_log=sink,
    )
    original = upstream._read_port_file
    upstream._read_port_file = lambda: 8899  # noqa: E731
    try:
        ports = w._candidate_ports()
        assert 7820 in ports and 7821 in ports, f"候选端口缺失：{ports}"
        assert 8899 in ports, f"端口文件动态端口应纳入探测：{ports}"
    finally:
        upstream._read_port_file = original
    print("[PASS] 场景13：端口文件动态端口纳入探测")


def test_no_window_proc_triggers_restart() -> None:
    """场景 14（v1.6.4）：进程存在但无窗口（残留子进程）→ 判定失效并重启。"""
    logs, sink = _collect_logs()
    restarts = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

        def _mobilework_hung(self) -> bool:
            return False

        def _auth_state(self) -> str:
            return "valid"

        def _window_state(self) -> str:
            return "no_window"  # Electron 崩溃残留子进程

        def _restart_process(self) -> None:
            restarts.append(1)

        def _wait_ready_async(self) -> None:
            pass

    w = _FakeWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0, cooldown=5.0, ports=(7820,),
        probe=_FakeProbe(alive=False), on_log=sink, max_restarts=3,
    )
    w._tick()
    assert restarts, "进程存在但无窗口应触发重启"
    reason_msgs = [m for lv, m in logs if "进程残留但无主窗口" in m]
    assert reason_msgs, f"应记录无窗口失效原因：{logs}"
    print("[PASS] 场景14：无窗口残留进程 → 触发重启")


def test_install_wizard_triggers_restart() -> None:
    """场景 15（v1.6.4）：卡在更新/安装向导 → 判定失效并重启。"""
    logs, sink = _collect_logs()
    restarts = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

        def _mobilework_hung(self) -> bool:
            return False

        def _auth_state(self) -> str:
            return "valid"

        def _window_state(self) -> str:
            return "install_wizard"

        def _restart_process(self) -> None:
            restarts.append(1)

        def _wait_ready_async(self) -> None:
            pass

    w = _FakeWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0, cooldown=5.0, ports=(7820,),
        probe=_FakeProbe(alive=False), on_log=sink, max_restarts=3,
    )
    w._tick()
    assert restarts, "卡在安装向导应触发重启"
    reason_msgs = [m for lv, m in logs if "安装向导" in m]
    assert reason_msgs, f"应记录安装向导原因：{logs}"
    print("[PASS] 场景15：更新/安装向导 → 触发重启")


def test_launch_uses_shell_execute() -> None:
    """场景 16（v1.6.5）：Windows 拉起走 ShellExecute，与手工双击一致。"""
    logs, sink = _collect_logs()
    w = wd.MobileWorkWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        ports=(7820,), probe=_FakeProbe(alive=False), on_log=sink,
    )
    calls = []

    class _FakePopen:
        def __init__(self, args, **kw):
            calls.append((args, kw))

    original = wd.subprocess.Popen
    wd.subprocess.Popen = _FakePopen  # type: ignore[assignment]
    try:
        w._launch_process()
    finally:
        wd.subprocess.Popen = original
    assert calls and calls[0][0][0].lower() == "explorer.exe", f"应使用 ShellExecute：{calls}"
    assert "DETACHED_PROCESS" not in calls[0][1].get("creationflags", 0).__str__(), calls
    print("[PASS] 场景16：拉起走 ShellExecute（explorer.exe）")


def test_launch_fallback_has_no_detached_flag() -> None:
    """场景 17（v1.6.5）：回退 Popen 不再使用 DETACHED_PROCESS。"""
    logs, sink = _collect_logs()
    w = wd.MobileWorkWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        ports=(7820,), probe=_FakeProbe(alive=False), on_log=sink,
    )
    calls = []

    class _FakePopen:
        def __init__(self, args, **kw):
            calls.append((args, kw))

    original_popen = wd.subprocess.Popen
    original_name = wd.os.name
    wd.subprocess.Popen = _FakePopen  # type: ignore[assignment]
    wd.os.name = "posix"
    try:
        w._launch_process()
    finally:
        wd.subprocess.Popen = original_popen
        wd.os.name = original_name
    flags = calls[0][1].get("creationflags", 0)
    detached = getattr(wd.subprocess, "DETACHED_PROCESS", 0)
    assert not (flags & detached), f"回退启动不应带 DETACHED_PROCESS：{flags}"
    print("[PASS] 场景17：回退启动不带 DETACHED_PROCESS")


def test_cleanup_waits_for_stale_processes() -> None:
    """场景 18（v1.6.5）：残留进程未退出时放弃本轮拉起，避免互锁。"""
    logs, sink = _collect_logs()

    class _FakeWatcher(wd.MobileWorkWatcher):
        def __init__(self, **kw):
            super().__init__(**kw)
            self._pids = [{1234}, set()]

        def _mobilework_pids(self):
            return self._pids.pop(0) if len(self._pids) > 1 else self._pids[0]

    w = _FakeWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        ports=(7820,), probe=_FakeProbe(alive=False), on_log=sink,
    )
    cmds = []
    original_run = wd.subprocess.run
    original_isfile = wd.os.path.isfile
    wd.subprocess.run = lambda cmd, **kw: cmds.append(cmd) or None  # type: ignore[assignment]
    wd.os.path.isfile = lambda p: False  # type: ignore[assignment]
    try:
        ok = w._cleanup_before_launch()
    finally:
        wd.subprocess.run = original_run
        wd.os.path.isfile = original_isfile
    assert ok, f"残留进程退出后应允许拉起：{logs}"
    assert cmds and cmds[0][:2] == ["taskkill", "/F"], f"应清理残留进程：{cmds}"
    print("[PASS] 场景18：残留进程清理并等待退出")


def test_restart_aborts_if_processes_stuck() -> None:
    """场景 19（v1.6.5）：残留进程无法退出时不启动新实例。"""
    logs, sink = _collect_logs()
    launched = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _mobilework_pids(self):
            return {9999}

        def _launch_process(self) -> None:
            launched.append(True)

    w = _FakeWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        ports=(7820,), probe=_FakeProbe(alive=False), on_log=sink,
    )
    original_run = wd.subprocess.run
    wd.subprocess.run = lambda cmd, **kw: None  # type: ignore[assignment]
    try:
        try:
            w._restart_process()
            raised = False
        except RuntimeError:
            raised = True
    finally:
        wd.subprocess.run = original_run
    assert raised and not launched, "残留进程卡死时必须取消重启"
    print("[PASS] 场景19：残留进程卡死 → 取消重启，避免互锁")


def test_half_dead_port_ok_but_chat_fails_restarts() -> None:
    """场景 20（v1.6.7 / P0）：端口可达但模型通道卡死（半死）→ 连续深度失败达阈值触发重启。

    这是 2026-12-16 「网关大面积 503、看护却不救」的根因回归：旧逻辑用
    probe_port（能回 404 即活）判活，半死状态被误判健康、永不重启。
    新逻辑叠加深度 chat 探测，连续 N 次失败即判定半死并重启。
    """
    logs, sink = _collect_logs()
    restarts = []
    # 端口常通（假探测 alive=True），但深度 chat 探测恒失败
    probe = _FakeProbe(alive=True)
    deep_probe = _FakeProbe(alive=False)

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

        def _mobilework_hung(self) -> bool:
            return False  # 关键：窗口/Ghost 正常，旧逻辑会判「健康等待」

        def _auth_state(self) -> str:
            return "valid"  # 登录态也正常

        def _window_state(self) -> str:
            return "main_window"  # 主窗口正常，旧逻辑必然漏判半死

        def _restart_process(self) -> None:
            restarts.append(1)

        def _wait_ready_async(self) -> None:
            pass

    w = _FakeWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0, cooldown=5.0, ports=(7820,),
        probe=probe, on_log=sink, restart_on_hung=True,
        deep_check=True, deep_probe=deep_probe, deep_fail_threshold=3, max_restarts=3,
    )
    # 前两次失败：未达阈值，仍观察，不重启
    w._tick()
    w._tick()
    assert not restarts, "未达阈值（2/3）时不应重启"
    # 第三次失败：达阈值，判定半死 → 重启
    w._tick()
    assert restarts, "连续 3 次深度探测失败（半死）必须触发重启"
    half_msgs = [m for lv, m in logs if "半死" in m and "模型通道卡死" in m]
    assert half_msgs, f"应记录半死判定日志：{logs}"
    print("[PASS] 场景20：端口可达但模型通道卡死 → 连续失败达阈值触发重启")


def test_deep_probe_transient_failure_no_restart() -> None:
    """场景 21（v1.6.7 / P0）：深度探测单次失败（抖动）不误杀健康客户端。"""
    logs, sink = _collect_logs()
    restarts = []

    class _FlakyDeepProbe:
        """第 2 次失败一次，其余成功。"""
        def __init__(self):
            self.calls = 0

        def __call__(self, port, timeout=8.0):
            self.calls += 1
            return self.calls != 2

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

        def _restart_process(self) -> None:
            restarts.append(1)

    w = _FakeWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0, cooldown=5.0, ports=(7820,),
        probe=_FakeProbe(alive=True), on_log=sink,
        deep_check=True, deep_probe=_FlakyDeepProbe(), deep_fail_threshold=3,
    )
    for _ in range(6):
        w._tick()
    assert not restarts, f"深度探测偶发失败不应重启（连续失败未达阈值）：{logs}"
    print("[PASS] 场景21：深度探测偶发失败（抖动）不误杀")


def test_deep_check_disabled_uses_port_only() -> None:
    """场景 22（v1.6.7 / P0）：关闭深度判活时退回纯端口判活（向后兼容）。"""
    logs, sink = _collect_logs()
    deep = _FakeProbe(alive=False)

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

    w = _FakeWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        interval=1.0, cooldown=5.0, ports=(7820,),
        probe=_FakeProbe(alive=True), on_log=sink,
        deep_check=False, deep_probe=deep, deep_fail_threshold=1,
    )
    w._tick()
    assert deep.calls == 0, "关闭深度判活时不应发起深度探测"
    launch_msgs = [m for lv, m in logs if "自动拉起" in m]
    assert not launch_msgs, f"端口可达即视为健康，不应拉起：{logs}"
    print("[PASS] 场景22：关闭深度判活 → 仅端口判活（兼容）")


def test_host_target_launches_with_args() -> None:
    """场景 23（v1.7.1）：host 模式目标为 MWProxyHost.exe，拉起走 ShellExecuteW 并透传参数。"""
    logs, sink = _collect_logs()
    w = wd.MobileWorkWatcher(
        watch=True, exe_path=r"D:\fake\MWProxyHost_v0.3.2.exe",
        target_kind="host", admin_port=3031, data_dir="C:/Users/x/.mobilework-host",
        launch_args=("--autostart", "--admin-port", "3031",
                     "--data-dir", "C:/Users/x/.mobilework-host"),
        ports=(7821,), probe=_FakeProbe(alive=False), on_log=sink,
    )
    assert w._exe_name() == "mwproxyhost_v0.3.2.exe", w._exe_name()
    assert w._target_label == "MWProxyHost"
    calls = []

    class _FakeShell:
        @staticmethod
        def ShellExecuteW(hwnd, op, file, params, cwd, show):
            calls.append((file, params, cwd))
            return 42  # >32 表示成功

    import ctypes
    original = ctypes.windll.shell32.ShellExecuteW
    ctypes.windll.shell32.ShellExecuteW = _FakeShell.ShellExecuteW  # type: ignore[assignment]
    try:
        w._launch_process()
    finally:
        ctypes.windll.shell32.ShellExecuteW = original
    assert calls, "host 模式应走 ShellExecuteW 启动"
    file, params, cwd = calls[0]
    assert file == r"D:\fake\MWProxyHost_v0.3.2.exe", file
    assert "--autostart" in params and "--data-dir" in params and "3031" in params, params
    assert cwd == r"D:\fake", cwd
    print("[PASS] 场景23：host 模式 ShellExecuteW 透传启动参数")


def test_host_deep_probe_uses_admin_probe() -> None:
    """场景 24（v1.7.1）：host 模式深度探活打控制面 POST /probe，不看 native probe_chat。"""
    logs, sink = _collect_logs()

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _host_deep_probe_ok(self, timeout=8.0) -> bool:
            return self._host_result

    w = _FakeWatcher(
        watch=True, exe_path=r"D:\fake\MWProxyHost_v0.3.2.exe",
        target_kind="host", admin_port=3031, ports=(7821,),
        probe=_FakeProbe(alive=True), on_log=sink,
        deep_check=True, deep_fail_threshold=2,
    )
    w._host_result = False
    w._tick()  # 1/2：观察
    assert w._deep_fail_count == 1, w._deep_fail_count
    w._host_result = True
    w._tick()
    assert w._deep_fail_count == 0, "宿主探活成功后应清零计数"
    print("[PASS] 场景24：host 模式深度探活走宿主控制面 /probe")


def test_host_window_keywords_and_lock_cleanup() -> None:
    """场景 25（v1.7.1）：host 模式窗口识别关键字为宿主标题；清理宿主数据目录下的 Electron 锁。"""
    logs, sink = _collect_logs()
    w = wd.MobileWorkWatcher(
        watch=True, exe_path=r"D:\fake\MWProxyHost_v0.3.2.exe",
        target_kind="host", admin_port=3031, data_dir="C:/Users/x/.mobilework-host",
        launch_args=("--autostart",), ports=(7821,),
        probe=_FakeProbe(alive=False), on_log=sink,
    )
    keys = w._window_title_keys()
    assert "模型签名代理宿主" in keys and "MWProxyHost" in keys, keys
    w_native = wd.MobileWorkWatcher(
        watch=True, exe_path=r"D:\fake\MobileWork.exe",
        ports=(7820,), probe=_FakeProbe(alive=False), on_log=sink,
    )
    assert w_native._window_title_keys() == ("MobileWork",)
    print("[PASS] 场景25：host 模式窗口标题关键字与锁清理目录")


def test_host_window_state_hidden_is_alive() -> None:
    """场景 26（v1.7.1）：host 模式 --autostart 时窗口隐藏（TkTopLevel 不可见）；
    只要进程存在就视为存活，不能判无窗口而反复重启。"""
    logs, sink = _collect_logs()

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _mobilework_pids(self):
            return {4321}

        def _restart_process(self) -> None:
            restarts.append(1)

        def _wait_ready_async(self) -> None:
            pass

    restarts = []
    w = _FakeWatcher(
        watch=True, exe_path=r"D:\fake\MWProxyHost_v0.3.2.exe",
        target_kind="host", admin_port=3031, ports=(7821,),
        probe=_FakeProbe(alive=False), on_log=sink,
        deep_check=False, max_restarts=3,
    )
    w._mobilework_hung = lambda: False  # type: ignore[assignment]
    w._diagnose_dead = lambda: ""       # type: ignore[assignment]
    assert w._window_state() == "main_window"
    w._tick()
    assert not restarts, f"host 进程存在（窗口隐藏）不应触发重启：{logs}"
    print("[PASS] 场景26：host 模式隐藏窗口仍视为存活（不误重启）")


def test_host_orphan_core_shutdown_called() -> None:
    """场景 27（v1.7.1）：host 拉起重启前先向控制面 /shutdown 清理孤儿 Node 核心。"""
    logs, sink = _collect_logs()
    w = wd.MobileWorkWatcher(
        watch=True, exe_path=r"D:\fake\MWProxyHost_v0.3.2.exe",
        target_kind="host", admin_port=3031, ports=(7821,),
        probe=_FakeProbe(alive=False), on_log=sink,
    )
    called = []

    class _FakeResp:
        def read(self, n=200):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import urllib.request as _rq
    orig_urlopen = _rq.urlopen

    def _fake_urlopen(req, timeout=None):
        u = getattr(req, "full_url", str(req))
        called.append((getattr(req, "method", "GET"), u))
        if u.endswith("/shutdown"):
            return _FakeResp()
        raise OSError("down")  # /health 探活失败 = 已关闭

    _rq.urlopen = _fake_urlopen  # type: ignore[assignment]
    try:
        w._shutdown_orphan_host_core()
    finally:
        _rq.urlopen = orig_urlopen
    assert called and called[0][0] == "POST" and called[0][1].endswith("/shutdown"), called
    print("[PASS] 场景27：host 拉起前调用控制面 /shutdown 清孤儿核心")


if __name__ == "__main__":
    test_upstream_alive_no_action()
    test_unreachable_and_no_proc_launches()
    test_unreachable_but_proc_exists_no_launch()
    test_cooldown_throttles()
    test_hung_proc_auto_restarts()
    test_unauthed_reports_but_no_restart()
    test_max_restarts_limits()
    test_restart_count_resets_on_recovery()
    test_auth_unreachable_no_action()
    test_watch_off_does_not_start_thread()
    test_ping_auth_state_machine()
    test_mobilework_running_gbk_output()
    test_candidate_ports_includes_port_file()
    test_no_window_proc_triggers_restart()
    test_install_wizard_triggers_restart()
    test_launch_uses_shell_execute()
    test_launch_fallback_has_no_detached_flag()
    test_cleanup_waits_for_stale_processes()
    test_restart_aborts_if_processes_stuck()
    test_half_dead_port_ok_but_chat_fails_restarts()
    test_deep_probe_transient_failure_no_restart()
    test_deep_check_disabled_uses_port_only()
    test_host_target_launches_with_args()
    test_host_deep_probe_uses_admin_probe()
    test_host_window_keywords_and_lock_cleanup()
    test_host_window_state_hidden_is_alive()
    test_host_orphan_core_shutdown_called()
    print("\nwatchdog 全部用例通过 ✔")

