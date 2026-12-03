"""watchdog 看护模块回归测试（纯标准库，不依赖真实 MobileWork）。

覆盖三类场景：
1. 上游端口可达 → 看护不动作（不拉起、不产告警）；
2. 端口不可达且 MobileWork.exe 不存在 → 自动拉起（调用 Popen）；
3. 端口不可达但进程存在 → 不拉起，只记录"等待进程恢复"。

通过注入假 probe / 假 exe 路径实现，可在无 MobileWork 环境的机器上运行。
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
    """场景 3：端口不可达但进程存在 → 不拉起，仅提示等待。"""
    logs, sink = _collect_logs()
    probe = _FakeProbe(alive=False)
    launched = []

    class _FakeWatcher(wd.MobileWorkWatcher):
        def _is_exe_present(self) -> bool:
            return True

        def _mobilework_running(self) -> bool:
            return True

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
    assert not launched, f"进程存在时不应拉起：{logs}"
    info_msgs = [m for lv, m in logs if "进程仍存在" in m]
    assert info_msgs, f"应提示进程仍存在：{logs}"
    print("[PASS] 场景3：进程存在 → 不拉起，仅提示等待")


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


def test_watch_off_does_not_start_thread() -> None:
    """总开关关闭时 start() 不启动线程。"""
    w = wd.MobileWorkWatcher(watch=False, exe_path="x")
    w.start()
    assert w._thread is None, "关闭看护时不应启动线程"
    w.stop()
    print("[PASS] 场景5：看护开关关闭，不启动线程")


if __name__ == "__main__":
    test_upstream_alive_no_action()
    test_unreachable_and_no_proc_launches()
    test_unreachable_but_proc_exists_no_launch()
    test_cooldown_throttles()
    test_watch_off_does_not_start_thread()
    print("\nwatchdog 全部用例通过 ✔")
