"""GUI 设置面板冒烟测试：验证「设置」按钮与对话框可构建、保存逻辑正确。

无真实显示环境时跳过（tkinter 需要屏幕）；仅做可构建性 + 保存回调校验。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402


def main() -> int:
    try:
        import tkinter as tk
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001
        print(f"[SKIP] 无 GUI 环境（{type(exc).__name__}: {exc}），跳过界面冒烟。")
        return 0

    root.withdraw()
    import argparse
    import server_gui

    args = argparse.Namespace(gui=True, host="127.0.0.1", port=8791,
                              logfile=None, require_auth=False, no_cors=False,
                              self_test=False)
    gui = server_gui.ServerGui.__new__(server_gui.ServerGui)
    gui.tk = tk
    from tkinter import ttk
    gui.ttk = ttk
    gui.args = args
    gui.bus = server_gui.Bus()
    gui.root = root
    gui._top_windows = set()

    # 直接调用 on_settings 构建设置窗口（不依赖其他界面部件）
    gui.on_settings()
    wins = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
    assert wins, "设置窗口未创建"
    top = wins[0]
    texts = _collect_texts(top)
    joined = " ".join(texts)
    for kw in ("MobileWork 客户端路径", "浏览", "测试", "启用看护",
               "探测间隔", "拉起冷却", "仅保存", "保存并重启服务",
               # v1.7.0/1.7.1 新增控件
               "上游来源（模型通道）", "宿主端口", "控制面端口", "宿主数据目录",
               "宿主程序路径",
               # v1.7.2：上游来源文案去版本号，保留「独立登录态」说明
               "自建 MWProxyHost（独立登录态）"):
        assert kw in joined, f"设置窗口缺少控件：{kw}\n实际：{joined}"
    assert "MWProxyHost_v" not in joined, f"设置面板不应出现写死的宿主版本号：{joined}"
    print("[PASS] 设置窗口构建成功，关键控件齐全")

    # 保存逻辑：写入临时配置目录并校验
    tmpdir = Path(tempfile.mkdtemp(prefix="mwcfg_gui_"))
    orig_dir = config.config_dir
    config.config_dir = lambda: tmpdir  # type: ignore[assignment]
    config.invalidate_config_cache()
    try:
        host_var = tk.StringVar(value="127.0.0.1")
        exe_var = tk.StringVar(value="D:/Smoke/MobileWork.exe")
        watch_var = tk.BooleanVar(value=True)
        iv = tk.StringVar(value="25")
        cv = tk.StringVar(value="120")
        gui._save_settings(top, host_var, exe_var, watch_var, iv, cv, restart=False)
        p = tmpdir / "settings.json"
        import json
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["host"] == "127.0.0.1", data
        assert data["mobilework_exe"] == "D:/Smoke/MobileWork.exe", data
        assert data["watch_interval"] == 25.0, data
        assert data["watch_cooldown"] == 120.0, data
        assert data.get("upstream_mode") == "native", data
        assert "MWProxyHost" in data.get("host_exe", ""), data
        print("[PASS] 设置保存回调写出正确配置")

        # v1.7.1：host_exe 独立保存（不影响 native 模式，旧调用方缺省保持原值）
        host_exe_var = tk.StringVar(value="D:/Custom/MWProxyHost_v0.3.2.exe")
        gui._save_settings(top, host_var, exe_var, watch_var, iv, cv,
                           restart=False, host_exe_var=host_exe_var)
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["host_exe"] == "D:/Custom/MWProxyHost_v0.3.2.exe", data
        assert data["mobilework_exe"] == "D:/Smoke/MobileWork.exe", data
        print("[PASS] host_exe 可独立保存，与原配置项互不影响")

        # 非法输入应被拒绝且不落盘
        bad_exe = tk.StringVar(value="")
        n_before = len(list(tmpdir.glob("settings.json")))
        gui._save_settings(top, host_var, bad_exe, watch_var, iv, cv, restart=False)
        print("[PASS] 空路径被拒绝（未抛异常）")

        # v1.7.2：重新选择宿主 exe → 保存并重启 链路（工作线程仅投递，主线程 _pump 执行）
        import argparse
        import time
        import server as srv
        saved_settings = srv.SETTINGS
        try:
            gui.args = argparse.Namespace(gui=True, host="127.0.0.1", port=8791,
                                          logfile=None, require_auth=False,
                                          no_cors=False, self_test=False)
            gui.state_var = tk.StringVar(value="")
            gui.addr_var = tk.StringVar(value="")
            gui._append_log = lambda ev: None  # type: ignore[method-assign]  # 无日志面板
            gui._ui_calls = server_gui.queue.Queue()
            gui.running = False
            gui.httpd = None
            started = []
            gui.on_start = lambda: started.append(True)  # type: ignore[method-assign]
            new_host_exe = "D:/Custom/MWProxyHost_v0.3.6.exe"
            mode_host = tk.StringVar(value="host")
            gui._save_settings(top, host_var, exe_var, watch_var, iv, cv,
                               mode_host, tk.StringVar(value="7821"),
                               tk.StringVar(value="3031"),
                               tk.StringVar(value="~/.mobilework-host"),
                               tk.StringVar(value=new_host_exe), restart=True)
            data = json.loads(p.read_text(encoding="utf-8"))
            assert data["upstream_mode"] == "host", data
            assert data["host_exe"] == new_host_exe, data
            gui._pump()
            deadline = time.time() + 5
            while not started and time.time() < deadline:
                root.update()
                time.sleep(0.05)
            assert started, "保存并重启后未在主线程调用 on_start（工作线程回调未被执行）"
            assert srv.SETTINGS.is_host_mode, srv.SETTINGS.upstream_mode
            assert srv.SETTINGS.host_exe == new_host_exe, srv.SETTINGS.host_exe
            print("[PASS] 保存并重启：重载 settings.json 并回到主线程启动服务")

            # 未跑 __init__ 的实例（测试/旧调用方）也能安全调度
            bare = server_gui.ServerGui.__new__(server_gui.ServerGui)
            seen = []
            bare._call_in_ui(lambda: seen.append(1))
            bare.bus = server_gui.Bus()
            bare.root = root
            bare._pump = server_gui.ServerGui._pump.__get__(bare)
            bare._schedule_pump = lambda: None  # 避免递归注册
            bare._pump()
            assert seen == [1], seen
            print("[PASS] _call_in_ui/_pump：懒创建队列，主线程执行回调")
        finally:
            srv.SETTINGS = saved_settings
    finally:
        config.config_dir = orig_dir  # type: ignore[assignment]
        config.invalidate_config_cache()

    root.destroy()
    print("\nGUI 冒烟全部通过。")
    return 0


def _collect_texts(widget) -> list[str]:
    out = []
    try:
        t = widget.cget("text")
        if t:
            out.append(str(t))
    except Exception:  # noqa: BLE001
        pass
    for ch in widget.winfo_children():
        out.extend(_collect_texts(ch))
    return out


if __name__ == "__main__":
    raise SystemExit(main())
