"""MobileWork OpenAI 兼容服务 —— 独立 Windows GUI 服务端。

这是一个可独立运行的服务端应用程序：

- 界面即为服务端主界面，**实时显示全部工作日志**（启动横幅、每个 HTTP 请求、
  上游调用、错误堆栈，全部逐行进入日志面板）；
- **显示所有大模型名称**：按服务商分组展示全部模型，含显示名、上下文窗口、
  输出上限、模态、是否为默认模型；
- 服务在界面进程内运行（后台线程），关闭窗口即停止服务。

启动方式：
    python server_gui.py                    # 独立启动 GUI 服务端
    python server_gui.py --port 8788
    python server.py --gui --port 8788      # 等价入口

与命令行模式（python server.py）的区别：
    命令行模式只写 stderr；GUI 模式把日志接入界面面板并可视化模型清单。
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass
from typing import Any

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import server as srv  # noqa: E402

# ---------------------------------------------------------------------------
# 图标资源
# ---------------------------------------------------------------------------

APP_ICON = "app.ico"      # 窗口 / exe 图标（多尺寸）
TRAY_ICON16 = "tray_16.png"  # 系统托盘小图标（16px）
TRAY_ICON32 = "tray_32.png"  # 系统托盘大图标（32px，Windows 高分屏）


def _resource_path(name: str) -> str | None:
    """定位资源文件：优先 PyInstaller 解包目录（_MEIPASS），其次源码目录。

    打包后图标与源码隔离，不能依赖 __file__ 相对路径。
    """
    base = getattr(sys, "_MEIPASS", None)
    if base:
        cand = os.path.join(base, name)
        if os.path.exists(cand):
            return cand
    cand = os.path.join(ROOT_DIR, name)
    if os.path.exists(cand):
        return cand
    # 相对当前目录（如从 assets/ 子目录启动的测试场景）
    cand = os.path.join(ROOT_DIR, "assets", name)
    if os.path.exists(cand):
        return cand
    return None


def load_tray_image(size: int = 32):
    """加载托盘图标为 PIL Image（供 pystray 使用），失败返回 None。"""
    path = _resource_path(TRAY_ICON32 if size >= 32 else TRAY_ICON16)
    if not path:
        return None
    try:
        from PIL import Image
        return Image.open(path)
    except Exception:  # noqa: BLE001
        return None

# ---------------------------------------------------------------------------
# 日志事件
# ---------------------------------------------------------------------------


@dataclass
class LogEvent:
    level: str
    text: str
    #: 结构化详情（HTTP 请求类日志由 server.py 采集，普通日志为 None）
    detail: dict[str, Any] | None = None


LOG_COLORS = {
    "server": "#d4d4d4",     # 服务端常规输出
    "request": "#7aa2f7",    # HTTP 请求
    "error": "#f26b5e",      # 错误
    "ok": "#4ec9a0",         # 成功
    "ui": "#c9a4ff",         # 界面操作
    "info": "#8ab4d8",       # 提示
}


class Bus:
    """线程安全事件队列（带容量上限，防止事件积压撑爆内存）。"""

    MAX_QUEUE = 5000  # 队列内最多缓存的事件数

    def __init__(self) -> None:
        self._q: queue.Queue[LogEvent] = queue.Queue(maxsize=self.MAX_QUEUE)

    def push(self, level: str, text: str,
             detail: dict[str, Any] | None = None) -> None:
        ev = LogEvent(level, text, detail)
        try:
            self._q.put_nowait(ev)
        except queue.Full:
            # 队列已满：丢弃最旧（宁可丢事件也不阻塞生产者线程）
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(ev)
            except queue.Full:
                pass

    def drain(self, limit: int = 500) -> list[LogEvent]:
        items: list[LogEvent] = []
        for _ in range(limit):
            try:
                items.append(self._q.get_nowait())
            except queue.Empty:
                break
        return items


# ---------------------------------------------------------------------------
# 服务端 GUI
# ---------------------------------------------------------------------------


class ServerGui:
    """服务端主窗口：日志面板 + 模型清单面板。"""

    def __init__(self, args: argparse.Namespace) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.args = args
        self.bus = Bus()
        self.httpd = None
        self.server_thread: threading.Thread | None = None
        self.running = False
        # v1.7.2：线程安全 UI 调度队列。Tk 的 root.after 只能在创建 Tk 的主线程
        # 调用；工作线程（启停服务/加载模型/看护）直接调 root.after 在部分环境会
        # 抛 "main thread is not in main loop" 或永久阻塞，导致「保存并重启服务」
        # 停服后再也起不来。工作线程只投递回调，由主线程 _pump 统一执行。
        self._ui_calls: "queue.Queue[Any]" = queue.Queue()
        self._log_count = 0
        self._request_count = 0
        self._error_count = 0
        self._logfh = None
        #: 与日志面板显示行一一对应的记录（结构化详情，供双击查看）
        self._log_records: deque[dict[str, Any]] = deque()
        #: 唯一的「日志详细信息」窗口：复用，避免每次双击都新建窗口
        self._detail_win = None
        self._detail_box = None
        self._detail_current: dict[str, Any] | None = None
        self._detail_seq = 0
        #: 所有弹出窗口（版本信息、日志详情），关闭窗口时统一清理
        self._top_windows: set = set()
        #: 系统托盘图标（pystray 实例；无 pystray 或失败时为 None，仅降级用经典关闭）
        self.tray_icon = None
        #: 是否「关闭/最小化只隐藏到托盘」（无托盘则退化为真实关闭）
        self.tray_enabled = False

        if getattr(args, "logfile", None):
            try:
                self._logfh = open(args.logfile, "w", encoding="utf-8", buffering=1)
            except OSError:
                self._logfh = None

        # 接管 server 模块的日志输出
        srv.set_log_sink(self._sink)

        self._build_window()
        self._init_tray()
        self._schedule_pump()

        # 自动启动服务
        self.root.after(300, self.on_start)

    # ------------------------------------------------------------------
    # 日志接入
    # ------------------------------------------------------------------

    def _sink(self, level: str, text: str,
              detail: dict[str, Any] | None = None) -> None:
        """server.log() 的接收器：分级后连同结构化详情一起投入队列。"""
        lvl = level
        if " 5" in text or "错误" in text or "Traceback" in text or "Error" in text:
            lvl = "error"
        elif "GET " in text or "POST " in text:
            lvl = "request"
        if isinstance(detail, dict) and detail.get("log_level") == "error":
            lvl = "error"
        self.bus.push(lvl, text, detail)

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------

    def _build_window(self) -> None:
        tk = self.tk
        ttk = self.ttk
        self.root = tk.Tk()
        self.root.title(f"MobileWork OpenAI 兼容服务 v{self._app_version()} —— 服务端")
        self.root.geometry("1280x820")
        self.root.minsize(1000, 660)
        self.root.configure(bg="#1e1e24")
        # 主窗口图标（exe 打包后由资源路径提供；失败则用 tk 默认图标）
        icon_path = _resource_path(APP_ICON)
        if icon_path:
            try:
                self.root.iconbitmap(icon_path)
            except (tk.TclError, Exception):  # noqa: BLE001
                pass

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#1e1e24")
        style.configure("TLabel", background="#1e1e24", foreground="#e6e6e6")
        style.configure("TButton", padding=(9, 4))
        style.configure("TNotebook", background="#1e1e24", borderwidth=0)
        style.configure("TNotebook.Tab", padding=(14, 7))
        style.configure("Treeview", background="#14141a", fieldbackground="#14141a",
                        foreground="#d4d4d4", rowheight=22)
        style.configure("Treeview.Heading", background="#252530", foreground="#9fb3c8")

        # 标题行（含版本徽标）
        head = ttk.Frame(self.root, padding=(12, 8, 12, 2))
        head.pack(fill="x")
        tk.Label(head, text="MobileWork OpenAI 兼容服务", bg="#1e1e24", fg="#ffffff",
                 font=("Microsoft YaHei UI", 14, "bold")).pack(side="left")
        # 版本徽标：点击弹出版本详情
        self.version_var = tk.StringVar(value=f"v{self._app_version()}")
        ver_lbl = tk.Label(head, textvariable=self.version_var, bg="#252530",
                           fg="#9fd3ff", font=("Consolas", 9, "bold"),
                           padx=8, pady=2, cursor="hand2")
        ver_lbl.pack(side="left", padx=(10, 0))
        ver_lbl.bind("<Button-1>", lambda e: self._show_version_info())
        self.state_var = tk.StringVar(value="服务：未启动")
        self.count_var = tk.StringVar(value="请求 0 · 错误 0 · 日志 0")
        tk.Label(head, textvariable=self.state_var, bg="#1e1e24", fg="#4ec9a0",
                 font=("Microsoft YaHei UI", 10, "bold")).pack(side="right", padx=(14, 0))
        tk.Label(head, textvariable=self.count_var, bg="#1e1e24", fg="#8b98a9",
                 font=("Microsoft YaHei UI", 9)).pack(side="right")

        # 操作条
        bar = ttk.Frame(self.root, padding=(12, 4, 12, 6))
        bar.pack(fill="x")
        ttk.Button(bar, text="▶ 启动服务", command=self.on_start).pack(side="left")
        ttk.Button(bar, text="■ 停止服务", command=self.on_stop).pack(side="left", padx=6)
        ttk.Button(bar, text="⬤ 健康检查", command=self.on_health).pack(side="left", padx=6)
        ttk.Button(bar, text="⟳ 刷新模型", command=self.on_refresh_models).pack(side="left", padx=6)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(bar, text="⧉ 复制对话补全地址",
                   command=lambda: self._copy_address("chat")).pack(side="left", padx=4)
        ttk.Button(bar, text="清空日志", command=self.on_clear_log).pack(side="left", padx=4)
        ttk.Button(bar, text="保存日志", command=self.on_save_log).pack(side="left", padx=6)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(bar, text="⚙ 设置", command=self.on_settings).pack(side="left", padx=4)

        # 地址提示：左键直接复制对话补全地址，右键弹出菜单复制其它地址
        self.addr_var = tk.StringVar(value="")
        addr_lbl = tk.Label(self.root, textvariable=self.addr_var, bg="#1e1e24",
                            fg="#7aa2f7", font=("Consolas", 9), anchor="w",
                            cursor="hand2")
        addr_lbl.pack(fill="x", padx=14)
        addr_lbl.bind("<Button-1>", lambda e: self._copy_address("chat"))
        addr_lbl.bind("<Button-3>", self._on_addr_right_click)
        self.addr_menu = tk.Menu(self.root, tearoff=0, bg="#252530", fg="#e6e6e6",
                                 activebackground="#3a3a46", activeforeground="#ffffff")
        for label, key in (
            ("复制对话补全地址 (/v1/chat/completions)", "chat"),
            ("复制模型清单地址 (/v1/models)", "models"),
            ("复制模型总览地址 (/v1/models/catalog)", "catalog"),
            ("复制健康检查地址 (/health)", "health"),
            ("复制版本信息地址 (/version)", "version"),
            ("复制 base_url", "base"),
        ):
            self.addr_menu.add_command(
                label=label, command=lambda k=key: self._copy_address(k))

        # 标签页
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(4, 10))
        self.tab_models = ttk.Frame(self.nb, padding=6)
        self.tab_log = ttk.Frame(self.nb, padding=6)
        self.nb.add(self.tab_models, text="模型清单")
        self.nb.add(self.tab_log, text="工作日志")

        self._build_models_tab()
        self._build_log_tab()

        # 关闭窗口 = 隐藏到托盘（托盘不可用时退化为真实退出）
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        # 最小化窗口 = 隐藏到托盘（Windows 托盘常驻的常见交互）
        try:
            self.root.bind("<Unmap>", self._on_minimize_hide)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # 版本信息
    # ------------------------------------------------------------------

    @staticmethod
    def _app_version() -> str:
        """当前应用版本（来自 version.py）。"""
        try:
            from version import full_version
            return full_version()
        except Exception:  # noqa: BLE001
            return "?"

    def _show_version_info(self) -> None:
        """点击版本徽标：弹窗显示版本详情与变更历史。"""
        try:
            from version import version_info
            info = version_info()
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"读取版本信息失败：{exc}")
            return
        import tkinter as tk
        top = tk.Toplevel(self.root)
        top.title("版本信息")
        top.geometry("580x420")
        top.minsize(460, 300)
        top.configure(bg="#1e1e24")
        self._top_windows.add(top)
        top.protocol("WM_DELETE_WINDOW", lambda: self._close_top(top))

        from tkinter import scrolledtext
        head = tk.Label(top, text=" mobilework-openai-api", bg="#1e1e24", fg="#e6e6e6",
                        font=("Consolas", 13, "bold"), anchor="w")
        head.pack(fill="x", padx=14, pady=(12, 2))
        ver = tk.Label(top,
                       text=f"版本 v{info.get('full_version')}（{info.get('stage')}）  "
                            f"构建日期 {info.get('build_date')}",
                       bg="#1e1e24", fg="#9fd3ff", font=("Consolas", 11), anchor="w")
        ver.pack(fill="x", padx=14, pady=(0, 8))

        hist = scrolledtext.ScrolledText(
            top, wrap="word", bg="#14141a", fg="#d4d4d4",
            insertbackground="#d4d4d4", font=("Consolas", 10), relief="flat")
        hist.pack(fill="both", expand=True, padx=14, pady=(0, 10))
        hist.insert("1.0", "变更历史：\n")
        for item in info.get("history", []):
            hist.insert("end", f"\n◉ v{item.get('version')}（{item.get('date')}）\n")
            hist.insert("end", f"  {item.get('changes', '')}\n")
        hist.configure(state="disabled")

        btn = tk.Button(top, text="复制", bg="#252530", fg="#9fd3ff",
                        relief="flat", activebackground="#30303a",
                        font=("Microsoft YaHei UI", 9),
                        command=lambda: self._copy_text(json.dumps(
                            info, ensure_ascii=False, indent=2)))
        btn.pack(anchor="e", padx=14, pady=(0, 10))

    # ------------------------------------------------------------------
    # 设置面板（持久化到 settings.json）
    # ------------------------------------------------------------------

    def on_settings(self) -> None:
        """打开「设置」对话框：上游来源（原生/自建宿主）、监听地址、MobileWork 路径与看护参数。"""
        import config as cfg
        import mw_upstream as upstream

        tk = self.tk
        top = tk.Toplevel(self.root)
        top.title("设置")
        top.geometry("780x730")
        top.minsize(700, 690)
        top.configure(bg="#1e1e24")
        top.transient(self.root)
        self._top_windows.add(top)
        top.protocol("WM_DELETE_WINDOW", lambda: self._close_top(top))

        # 当前生效值（含环境变量/文件/默认）
        cur = srv.SETTINGS
        host_var = tk.StringVar(value=cur.host)
        exe_var = tk.StringVar(value=cur.mobilework_exe)
        watch_var = tk.BooleanVar(value=cur.watch_mobilework)
        interval_var = tk.StringVar(value=f"{cur.watch_interval:g}")
        cooldown_var = tk.StringVar(value=f"{cur.watch_cooldown:g}")
        # v1.7.0 上游来源：native=原生 MobileWork 客户端 / host=自建 MWProxyHost（独立登录态）
        # v1.7.2：文案不写死宿主版本号（宿主会迭代 v0.3.x，文字带 _v0.3.2 会误导）
        mode_var = tk.StringVar(value="host" if cur.is_host_mode else "native")
        host_port_var = tk.StringVar(value=str(cur.host_port))
        host_admin_var = tk.StringVar(value=str(cur.host_admin_port))
        host_dir_var = tk.StringVar(value=cur.host_data_dir)
        host_exe_var = tk.StringVar(value=cur.host_exe)

        pad = {"padx": 16}

        head = tk.Label(top, text=" 服务设置", bg="#1e1e24", fg="#ffffff",
                        font=("Microsoft YaHei UI", 13, "bold"), anchor="w")
        head.pack(fill="x", pady=(12, 2))
        path_hint = tk.Label(
            top, text=f"配置文件：{cfg.config_path()}",
            bg="#1e1e24", fg="#8b98a9", font=("Consolas", 9), anchor="w")
        path_hint.pack(fill="x", **pad, pady=(0, 10))

        # ---- 上游来源（v1.7.0）----
        tk.Label(top, text="上游来源（模型通道）", bg="#1e1e24",
                 fg="#9fd3ff", font=("Microsoft YaHei UI", 10, "bold"),
                 anchor="w").pack(fill="x", **pad, pady=(4, 2))
        mode_row = tk.Frame(top, bg="#1e1e24")
        mode_row.pack(fill="x", **pad)
        tk.Radiobutton(mode_row, text="原生 MobileWork（7820 自动发现）",
                       variable=mode_var, value="native",
                       bg="#1e1e24", fg="#e6e6e6", selectcolor="#252530",
                       activebackground="#1e1e24", activeforeground="#ffffff",
                       font=("Microsoft YaHei UI", 10), anchor="w",
                       highlightthickness=0).pack(side="left")
        tk.Radiobutton(mode_row, text="自建 MWProxyHost（独立登录态）",
                       variable=mode_var, value="host",
                       bg="#1e1e24", fg="#e6e6e6", selectcolor="#252530",
                       activebackground="#1e1e24", activeforeground="#ffffff",
                       font=("Microsoft YaHei UI", 10), anchor="w",
                       highlightthickness=0).pack(side="left", padx=(18, 0))

        # 自建宿主参数（仅 host 模式生效；native 模式下置灰）
        hgrid = tk.Frame(top, bg="#1e1e24")
        hgrid.pack(fill="x", **pad, pady=(4, 0))
        tk.Label(hgrid, text="宿主端口", bg="#1e1e24", fg="#c8c8c8",
                 font=("Microsoft YaHei UI", 9)).grid(row=0, column=0, sticky="w")
        hp_entry = tk.Entry(hgrid, textvariable=host_port_var, width=8, bg="#14141a",
                            fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat",
                            font=("Consolas", 10))
        hp_entry.grid(row=0, column=1, padx=(6, 18), ipady=3)
        tk.Label(hgrid, text="控制面端口", bg="#1e1e24", fg="#c8c8c8",
                 font=("Microsoft YaHei UI", 9)).grid(row=0, column=2, sticky="w")
        ha_entry = tk.Entry(hgrid, textvariable=host_admin_var, width=8, bg="#14141a",
                            fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat",
                            font=("Consolas", 10))
        ha_entry.grid(row=0, column=3, padx=(6, 18), ipady=3)
        tk.Label(hgrid, text="宿主数据目录", bg="#1e1e24", fg="#c8c8c8",
                 font=("Microsoft YaHei UI", 9)).grid(row=0, column=4, sticky="w")
        hd_entry = tk.Entry(hgrid, textvariable=host_dir_var, width=26, bg="#14141a",
                            fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat",
                            font=("Consolas", 10))
        hd_entry.grid(row=0, column=5, padx=(6, 0), ipady=3)
        # v1.7.1：自建宿主 exe 路径（host 模式看护拉起它）
        hrow = tk.Frame(top, bg="#1e1e24")
        hrow.pack(fill="x", **pad, pady=(4, 0))
        tk.Label(hrow, text="宿主程序路径", bg="#1e1e24", fg="#c8c8c8",
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        he_entry = tk.Entry(hrow, textvariable=host_exe_var, bg="#14141a",
                            fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat",
                            font=("Consolas", 10))
        he_entry.pack(side="left", fill="x", expand=True, padx=(8, 0), ipady=3)
        tk.Button(hrow, text="浏览…", bg="#252530", fg="#9fd3ff", relief="flat",
                  activebackground="#30303a", font=("Microsoft YaHei UI", 9),
                  command=lambda: self._browse_exe(top, host_exe_var,
                                                   title="选择 MWProxyHost 可执行文件")
                  ).pack(side="left", padx=(6, 0))
        tk.Button(hrow, text="测试", bg="#252530", fg="#9fd3ff", relief="flat",
                  activebackground="#30303a", font=("Microsoft YaHei UI", 9),
                  command=lambda: self._test_exe(host_exe_var)).pack(
                      side="left", padx=(6, 0))
        host_exe_status = tk.Label(top, text="", bg="#1e1e24", fg="#8b98a9",
                                   font=("Microsoft YaHei UI", 9), anchor="w")
        host_exe_status.pack(fill="x", **pad, pady=(2, 0))

        def _refresh_host_exe_status(*_a) -> None:
            p = host_exe_var.get().strip()
            if mode_var.get() != "host":
                host_exe_status.configure(
                    text="宿主程序路径仅在「自建 MWProxyHost」模式下使用（看护拉起/重启宿主）。",
                    fg="#8b98a9")
            elif not p:
                host_exe_status.configure(text="⚠ 路径为空，host 模式看护将无法自动拉起。",
                                          fg="#e0a33a")
            elif os.path.exists(p):
                host_exe_status.configure(text="✓ 路径存在。", fg="#4ec9a0")
            else:
                host_exe_status.configure(text="⚠ 该路径不存在，host 模式看护只告警、不会拉起。",
                                          fg="#f26b5e")
        host_exe_var.trace_add("write", _refresh_host_exe_status)
        mode_var.trace_add("write", _refresh_host_exe_status)
        _refresh_host_exe_status()
        mode_status = tk.Label(top, text="", bg="#1e1e24", fg="#8b98a9",
                               font=("Microsoft YaHei UI", 9), anchor="w",
                               justify="left")
        mode_status.pack(fill="x", **pad, pady=(4, 0))

        def _refresh_mode_status(*_a) -> None:
            """实时显示当前选择的上游来源摘要 + 探测结果。"""
            if mode_var.get() == "host":
                port = host_port_var.get().strip() or "7821"
                adm = host_admin_var.get().strip() or "3031"
                d = host_dir_var.get().strip() or "~/.mobilework-host"
                hdir = os.path.expanduser(d)
                pf = os.path.join(hdir, "model-proxy-port")
                hint = f"自建 MWProxyHost：8788 → 127.0.0.1:{port}（控制面 :{adm}，数据目录 {hdir}）\n"
                hint += ("  端口文件存在：" + (os.path.exists(pf) and "是" or "否")
                         + "；providers.jsonc：" + (
                             "存在" if os.path.exists(os.path.join(hdir, "config", "providers.jsonc"))
                             else "缺失"))
                # 宿主控制面在线状态（非阻塞短超时）
                try:
                    st = upstream.host_status(timeout=1.0, force=True)
                    if st.get("ok"):
                        tok = st.get("tokenState")
                        acct = (st.get("account") or {}).get("username") or "-"
                        hint += (f"\n  宿主状态：运行中 {'就绪' if st.get('ready') else '未就绪'}"
                                 f" · 账号 {acct} · 登录态 {tok}"
                                 f" · 模型 {len(st.get('providers') or [])} 个")
                    else:
                        hint += f"\n  宿主控制面不可达（{st.get('error', '未启动')}）"
                except Exception as exc:  # noqa: BLE001
                    hint += f"\n  宿主状态探测失败：{exc}"
                mode_status.configure(text=hint, fg="#4ec9a0")
                for w in (hp_entry, ha_entry, hd_entry, he_entry):
                    w.configure(state="normal", bg="#14141a", fg="#e6e6e6")
            else:
                mode_status.configure(
                    text="原生 MobileWork：8788 自动发现 ~/.mobilework/model-proxy-port 或 7820..7823 端口；"
                         "看护会按下方「看护」设置自动拉起 MobileWork.exe。",
                    fg="#8b98a9")
                for w in (hp_entry, ha_entry, hd_entry, he_entry):
                    w.configure(state="disabled", bg="#23232b", fg="#7a7a85")
        mode_var.trace_add("write", _refresh_mode_status)
        for v in (host_port_var, host_admin_var, host_dir_var, host_exe_var):
            v.trace_add("write", _refresh_mode_status)
        _refresh_mode_status()

        # ---- 监听地址 ----
        tk.Label(top, text="监听地址（host）", bg="#1e1e24",
                 fg="#9fd3ff", font=("Microsoft YaHei UI", 10, "bold"),
                 anchor="w").pack(fill="x", **pad, pady=(10, 2))
        host_row = tk.Frame(top, bg="#1e1e24")
        host_row.pack(fill="x", **pad)
        tk.Entry(host_row, textvariable=host_var, bg="#14141a", fg="#e6e6e6",
                 insertbackground="#e6e6e6", relief="flat",
                 font=("Consolas", 10)).pack(side="left", fill="x", expand=True,
                                             ipady=5)
        host_status = tk.Label(top, text="", bg="#1e1e24", fg="#8b98a9",
                               font=("Microsoft YaHei UI", 9), anchor="w")
        host_status.pack(fill="x", **pad, pady=(2, 0))

        def _refresh_host_status(*_a) -> None:
            h = host_var.get().strip()
            if h in ("0.0.0.0", "::"):
                host_status.configure(
                    text="0.0.0.0 = 监听所有网卡，局域网内其他机器可访问（重启生效）。",
                    fg="#4ec9a0")
            elif h in ("127.0.0.1", "localhost"):
                host_status.configure(
                    text="127.0.0.1 = 仅本机可访问（默认）。", fg="#8b98a9")
            elif h:
                host_status.configure(
                    text=f"将仅监听 {h}，请确认该地址为本机网卡 IP。", fg="#e0a33a")
            else:
                host_status.configure(text="留空表示 127.0.0.1。", fg="#8b98a9")
        host_var.trace_add("write", _refresh_host_status)
        _refresh_host_status()

        # ---- MobileWork.exe 路径 ----
        tk.Label(top, text="MobileWork 客户端路径（MOBILEWORK_EXE，仅原生模式使用）",
                 bg="#1e1e24", fg="#9fd3ff",
                 font=("Microsoft YaHei UI", 10, "bold"),
                 anchor="w").pack(fill="x", **pad, pady=(8, 2))
        row = tk.Frame(top, bg="#1e1e24")
        row.pack(fill="x", **pad)
        ent = tk.Entry(row, textvariable=exe_var, bg="#14141a", fg="#e6e6e6",
                       insertbackground="#e6e6e6", relief="flat",
                       font=("Consolas", 10))
        ent.pack(side="left", fill="x", expand=True, ipady=5)
        tk.Button(row, text="浏览…", bg="#252530", fg="#9fd3ff", relief="flat",
                  activebackground="#30303a", font=("Microsoft YaHei UI", 9),
                  command=lambda: self._browse_exe(top, exe_var)).pack(
                      side="left", padx=(6, 0))
        tk.Button(row, text="测试", bg="#252530", fg="#9fd3ff", relief="flat",
                  activebackground="#30303a", font=("Microsoft YaHei UI", 9),
                  command=lambda: self._test_exe(exe_var)).pack(
                      side="left", padx=(6, 0))
        exe_status = tk.Label(top, text="", bg="#1e1e24", fg="#8b98a9",
                              font=("Microsoft YaHei UI", 9), anchor="w")
        exe_status.pack(fill="x", **pad, pady=(2, 0))

        def _refresh_exe_status(*_a) -> None:
            p = exe_var.get().strip()
            if not p:
                exe_status.configure(text="⚠ 路径为空，看护将无法自动拉起。", fg="#e0a33a")
            elif os.path.exists(p):
                exe_status.configure(text="✓ 路径存在。", fg="#4ec9a0")
            else:
                exe_status.configure(text="⚠ 该路径不存在，看护只会告警、不会拉起。",
                                     fg="#f26b5e")
        exe_var.trace_add("write", _refresh_exe_status)
        _refresh_exe_status()

        # ---- 看护开关 ----
        tk.Label(top, text="看护（上游客户端退出时自动拉起：原生模式→MobileWork.exe，host 模式→MWProxyHost）",
                 bg="#1e1e24", fg="#9fd3ff", font=("Microsoft YaHei UI", 10, "bold"),
                 anchor="w").pack(fill="x", **pad, pady=(10, 2))
        chk = tk.Checkbutton(top, text="启用看护", variable=watch_var,
                             bg="#1e1e24", fg="#e6e6e6", selectcolor="#252530",
                             activebackground="#1e1e24", activeforeground="#ffffff",
                             font=("Microsoft YaHei UI", 10), anchor="w",
                             highlightthickness=0)
        chk.pack(fill="x", **pad)

        grid = tk.Frame(top, bg="#1e1e24")
        grid.pack(fill="x", **pad, pady=(4, 0))
        tk.Label(grid, text="探测间隔（秒）", bg="#1e1e24", fg="#c8c8c8",
                 font=("Microsoft YaHei UI", 9)).grid(row=0, column=0, sticky="w")
        tk.Entry(grid, textvariable=interval_var, width=10, bg="#14141a",
                 fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat",
                 font=("Consolas", 10)).grid(row=0, column=1, padx=(8, 24), ipady=3)
        tk.Label(grid, text="拉起冷却（秒）", bg="#1e1e24", fg="#c8c8c8",
                 font=("Microsoft YaHei UI", 9)).grid(row=0, column=2, sticky="w")
        tk.Entry(grid, textvariable=cooldown_var, width=10, bg="#14141a",
                 fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat",
                 font=("Consolas", 10)).grid(row=0, column=3, padx=(8, 0), ipady=3)

        # ---- 底部提示 + 按钮 ----
        tip = tk.Label(top, text="保存后写入配置文件；重启服务后新配置生效（上游来源切换会自动重启服务）。",
                       bg="#1e1e24", fg="#8b98a9",
                       font=("Microsoft YaHei UI", 9), anchor="w")
        tip.pack(fill="x", **pad, pady=(10, 0))

        btns = tk.Frame(top, bg="#1e1e24")
        btns.pack(fill="x", **pad, pady=(8, 12))
        tk.Button(btns, text="保存并重启服务", bg="#2d5a3d", fg="#e8fff0",
                  relief="flat", activebackground="#356b49",
                  font=("Microsoft YaHei UI", 10, "bold"),
                  command=lambda: self._save_settings(
                      top, host_var, exe_var, watch_var, interval_var,
                      cooldown_var, mode_var, host_port_var, host_admin_var,
                      host_dir_var, host_exe_var, restart=True)).pack(side="left")
        tk.Button(btns, text="仅保存", bg="#252530", fg="#9fd3ff",
                  relief="flat", activebackground="#30303a",
                  font=("Microsoft YaHei UI", 10),
                  command=lambda: self._save_settings(
                      top, host_var, exe_var, watch_var, interval_var,
                      cooldown_var, mode_var, host_port_var, host_admin_var,
                      host_dir_var, host_exe_var, restart=False)).pack(side="left", padx=8)
        tk.Button(btns, text="取消", bg="#252530", fg="#e6e6e6",
                  relief="flat", activebackground="#30303a",
                  font=("Microsoft YaHei UI", 10),
                  command=lambda: self._close_top(top)).pack(side="right")

    def _browse_exe(self, parent, var, title: str = "选择 MobileWork.exe") -> None:
        """文件选择对话框，定位 MobileWork.exe / MWProxyHost 可执行文件。"""
        from tkinter import filedialog
        initial = os.path.dirname(var.get().strip()) or "D:/Program Files/MobileWork"
        path = filedialog.askopenfilename(
            parent=parent, title=title,
            initialdir=initial if os.path.isdir(initial) else None,
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")])
        if path:
            var.set(os.path.normpath(path))

    def _test_exe(self, var) -> None:
        """测试给定路径是否存在且可执行。"""
        p = var.get().strip()
        if not p:
            self.bus.push("warn", "路径为空，无法测试。")
            return
        if not os.path.exists(p):
            self.bus.push("error", f"路径不存在：{p}")
            return
        if not os.path.isfile(p):
            self.bus.push("error", f"不是文件：{p}")
            return
        self.bus.push("ok", f"路径有效：{p}")

    def _save_settings(self, top, host_var, exe_var, watch_var,
                       interval_var, cooldown_var, mode_var=None,
                       host_port_var=None, host_admin_var=None,
                       host_dir_var=None, host_exe_var=None, *, restart: bool) -> None:
        """校验并写入 settings.json，可选重启服务使其生效。

        v1.7.0：新增上游来源（mode_var: native/host）与自建宿主参数
        （host_port_var/host_admin_var/host_dir_var）；这些参数缺省时保持原值，
        便于旧调用方/旧测试兼容。
        v1.7.1：新增 host_exe_var（宿主 exe 路径，host 模式看护拉起用）。
        """
        import config as cfg

        cur = srv.SETTINGS
        host = host_var.get().strip() or "127.0.0.1"
        exe = exe_var.get().strip()
        mode = (mode_var.get().strip().lower() if mode_var is not None
                else ("host" if cur.is_host_mode else "native"))
        if mode not in ("native", "host"):
            mode = "native"
        if mode == "native" and not exe:
            self.bus.push("error", "原生模式下 MobileWork 路径不能为空，未保存。")
            return
        try:
            interval = float(interval_var.get().strip())
            cooldown = float(cooldown_var.get().strip())
        except ValueError:
            self.bus.push("error", "间隔/冷却必须是数字，未保存。")
            return
        if interval < 1:
            self.bus.push("error", "探测间隔须 ≥ 1 秒，未保存。")
            return
        if cooldown < 5:
            self.bus.push("error", "拉起冷却须 ≥ 5 秒，未保存。")
            return
        if host not in ("127.0.0.1", "localhost", "0.0.0.0", "::"):
            import ipaddress
            try:
                ipaddress.ip_address(host)
            except ValueError:
                self.bus.push("error",
                              f"监听地址「{host}」不是合法 IP（可用 0.0.0.0/127.0.0.1），未保存。")
                return
        # 自建宿主参数校验
        try:
            host_port = int((host_port_var.get() if host_port_var is not None
                             else str(cur.host_port)).strip() or "7821")
            host_admin = int((host_admin_var.get() if host_admin_var is not None
                              else str(cur.host_admin_port)).strip() or "3031")
        except ValueError:
            self.bus.push("error", "宿主端口/控制面端口必须是数字，未保存。")
            return
        if not (1 <= host_port <= 65535) or not (1 <= host_admin <= 65535):
            self.bus.push("error", "宿主端口/控制面端口范围须为 1-65535，未保存。")
            return
        host_dir = ((host_dir_var.get() if host_dir_var is not None
                     else cur.host_data_dir).strip() or "~/.mobilework-host")
        # v1.7.1：host 模式宿主程序路径（看护拉起它；缺省/旧调用方保持原值）
        host_exe = ((host_exe_var.get() if host_exe_var is not None
                     else cur.host_exe).strip() or cur.host_exe)

        updates = {
            "host": host,
            "mobilework_exe": exe,
            "watch_mobilework": bool(watch_var.get()),
            "watch_interval": interval,
            "watch_cooldown": cooldown,
            "upstream_mode": mode,
            "host_port": host_port,
            "host_admin_port": host_admin,
            "host_data_dir": host_dir,
            "host_exe": host_exe,
        }
        try:
            path = cfg.save_config_file(updates)
        except OSError as exc:
            self.bus.push("error", f"写入配置失败：{exc}")
            return

        self.bus.push("ok", f"设置已保存到 {path}")
        if host != "127.0.0.1":
            self.bus.push("info", f"监听地址已设为 {host}（重启服务后局域网可访问）。")
        if mode == "host":
            self.bus.push("info", f"上游来源：自建 MWProxyHost（独立登录态）→ 端口 {host_port}"
                                  f"（控制面 {host_admin}，数据目录 {host_dir}）；"
                                  f"看护将自动拉起/重启宿主（{host_exe}）。")
            if not os.path.exists(host_exe):
                self.bus.push("warn", f"注意：宿主程序路径不存在（{host_exe}），"
                                      f"host 模式看护只告警不拉起。")
        else:
            if os.path.exists(exe):
                self.bus.push("info", f"上游来源：原生 MobileWork（{exe}）。")
            else:
                self.bus.push("warn", f"注意：客户端路径不存在（{exe}），看护只告警不拉起。")
        # 上游来源变化：立即同步到 mw_upstream（即使不重启服务，/health 也能反映）
        try:
            srv.apply_upstream_config(cfg.Settings())
        except Exception:  # noqa: BLE001
            pass
        self._close_top(top)

        if restart:
            self.bus.push("ui", "正在重启服务以应用新设置…")
            self._restart_service()

    def _restart_service(self) -> None:
        """停止（若在运行）后重新启动服务，使新配置生效。

        v1.7.2：重启前重新从 settings.json 读取配置（build_settings 重载
        srv.SETTINGS 并 apply_upstream_config），否则新保存的 upstream_mode /
        host_exe 不生效；工作线程用 _call_in_ui 回主线程启动，不用 root.after。
        """
        def _worker() -> None:
            try:
                if self.httpd and self.running:
                    srv.stop_watchdog()
                    self.httpd.shutdown()
                    self.httpd.server_close()
                self.running = False
                self.httpd = None
            except Exception as exc:  # noqa: BLE001
                self.bus.push("error", f"重启停服异常：{exc}")
            # 稍等端口释放后按新配置重建
            time.sleep(0.5)
            self._call_in_ui(self._reload_and_start)
        threading.Thread(target=_worker, daemon=True).start()

    def _reload_and_start(self) -> None:
        """主线程：重载配置并重新启动服务（保存并重启 / 托盘重启共用）。"""
        try:
            import config as cfg
            cfg.invalidate_config_cache()
            srv.SETTINGS = srv.build_settings(self.args)
            self.bus.push("info", "已按 settings.json 重新加载配置（上游来源："
                                  f"{'自建 MWProxyHost（独立登录态）' if srv.SETTINGS.is_host_mode else '原生 MobileWork'}）。")
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"重新加载配置失败：{type(exc).__name__}: {exc}")
        # 强制状态复位，避免 running 标志残留导致 on_start 直接返回
        self.running = False
        self.on_start()

    # ------------------------------------------------------------------
    # 模型清单面板
    # ------------------------------------------------------------------

    def _build_models_tab(self) -> None:
        tk = self.tk
        ttk = self.ttk

        top = ttk.Frame(self.tab_models)
        top.pack(fill="x")
        self.model_summary = tk.StringVar(value="尚未加载模型清单")
        tk.Label(top, textvariable=self.model_summary, bg="#1e1e24", fg="#e0a33a",
                 font=("Microsoft YaHei UI", 10, "bold"), anchor="w").pack(side="left")
        ttk.Button(top, text="复制全部模型名", command=self.on_copy_models).pack(side="right")

        # 服务商汇总
        ttk.Label(self.tab_models, text="按服务商分组：").pack(anchor="w", pady=(6, 0))
        pcols = ("provider", "name", "count", "default", "base_url")
        self.prov_tree = ttk.Treeview(self.tab_models, columns=pcols,
                                      show="headings", height=6)
        for col, text, width in (
            ("provider", "服务商 ID", 210), ("name", "显示名称", 120),
            ("count", "模型数", 70), ("default", "默认模型", 170),
            ("base_url", "上游地址", 380),
        ):
            self.prov_tree.heading(col, text=text)
            self.prov_tree.column(col, width=width, anchor="w")
        self.prov_tree.pack(fill="x", pady=(2, 6))
        # 右键复制菜单（服务商汇总：复制 IP/上游地址、服务商 ID）
        self.prov_menu = tk.Menu(self.root, tearoff=0, bg="#252530", fg="#e6e6e6",
                                 activebackground="#3a3a46", activeforeground="#ffffff")
        self.prov_menu.add_command(label="复制上游地址（IP）",
                                   command=lambda: self._copy_provider_value(0))
        self.prov_menu.add_command(label="复制服务商 ID",
                                   command=lambda: self._copy_provider_value(1))
        self.prov_menu.add_command(label="复制默认模型",
                                   command=lambda: self._copy_provider_value(2))
        self.prov_tree.bind("<Button-3>", self._on_prov_right_click)

        # 模型明细
        ttk.Label(self.tab_models, text="全部模型（名称 · 上下文 · 输出上限 · 模态）：").pack(anchor="w")
        mcols = ("full_id", "model_name", "provider", "context", "output", "modal", "default")
        self.model_tree = ttk.Treeview(self.tab_models, columns=mcols, show="headings")
        for col, text, width in (
            ("full_id", "模型 ID（可直接调用）", 300), ("model_name", "模型名称", 170),
            ("provider", "所属服务商", 170), ("context", "上下文窗口", 110),
            ("output", "输出上限", 90), ("modal", "输入模态", 110),
            ("default", "默认", 60),
        ):
            self.model_tree.heading(col, text=text)
            self.model_tree.column(col, width=width, anchor="w")
        self.model_tree.pack(fill="both", expand=True, pady=(2, 0))
        self.model_tree.bind("<Double-1>", lambda e: self.on_copy_selected_model())
        # 右键复制菜单（模型明细：复制模型 ID / 模型名称 / 所属服务商）
        self.model_menu = tk.Menu(self.root, tearoff=0, bg="#252530", fg="#e6e6e6",
                                  activebackground="#3a3a46", activeforeground="#ffffff")
        self.model_menu.add_command(label="复制模型 ID",
                                    command=lambda: self._copy_model_value(0))
        self.model_menu.add_command(label="复制模型名称",
                                    command=lambda: self._copy_model_value(1))
        self.model_menu.add_command(label="复制所属服务商",
                                    command=lambda: self._copy_model_value(2))
        self.model_menu.add_separator()
        self.model_menu.add_command(label="复制整行（\tTab 分隔）",
                                    command=self._copy_model_row)
        self.model_tree.bind("<Button-3>", self._on_model_right_click)

        # 裸模型名列表（便于直观查看所有大模型名称）
        ttk.Label(self.tab_models, text="模型名称一览（裸名，可直接用作 model 参数）：").pack(
            anchor="w", pady=(8, 0))
        self.name_list = tk.Listbox(self.tab_models, height=6, bg="#14141a",
                                    fg="#9fd3ff", relief="flat",
                                    font=("Consolas", 9), activestyle="none")
        self.name_list.pack(fill="x", pady=(2, 0))
        # 右键复制：裸模型名
        self.namelist_menu = tk.Menu(self.root, tearoff=0, bg="#252530", fg="#e6e6e6",
                                     activebackground="#3a3a46", activeforeground="#ffffff")
        self.namelist_menu.add_command(label="复制模型名称",
                                       command=self._copy_name_list_selected)
        self.namelist_menu.add_command(label="复制全部模型名",
                                       command=self.on_copy_models)
        self.name_list.bind("<Button-3>", self._on_namelist_right_click)

    # ------------------------------------------------------------------
    # 右键复制（模型清单）
    # ------------------------------------------------------------------

    def _on_prov_right_click(self, event) -> None:
        ident = self.prov_tree.identify_row(event.y)
        if not ident:
            return
        self.prov_tree.selection_set(ident)
        self.prov_tree.focus(ident)
        col = self.prov_tree.identify_column(event.x)
        try:
            col_idx = int(col.replace("#", "")) - 1
        except ValueError:
            col_idx = 0
        self._prov_right_col = col_idx
        try:
            self.prov_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.prov_menu.grab_release()

    def _copy_provider_value(self, field: int) -> None:
        sel = self.prov_tree.selection()
        if not sel:
            return
        values = self.prov_tree.item(sel[0], "values")
        # 列：provider, name, count, default, base_url
        mapping = {0: 4, 1: 0, 2: 3}  # IP/上游地址 → base_url; 服务商ID → provider; 默认模型 → default
        idx = mapping.get(field)
        if idx is None or idx >= len(values):
            return
        text = str(values[idx])
        self._copy_and_report(text, f"已复制上游地址：{text}" if field == 0
                              else f"已复制服务商信息：{text}")

    def _on_model_right_click(self, event) -> None:
        ident = self.model_tree.identify_row(event.y)
        if not ident:
            return
        self.model_tree.selection_set(ident)
        self.model_tree.focus(ident)
        try:
            self.model_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.model_menu.grab_release()

    def _copy_model_value(self, field: int) -> None:
        sel = self.model_tree.selection()
        if not sel:
            return
        values = self.model_tree.item(sel[0], "values")
        if field >= len(values):
            return
        text = str(values[field])
        label = {0: "模型 ID", 1: "模型名称", 2: "所属服务商"}.get(field, "内容")
        self._copy_and_report(text, f"已复制{label}：{text}")

    def _copy_model_row(self) -> None:
        sel = self.model_tree.selection()
        if not sel:
            return
        values = self.model_tree.item(sel[0], "values")
        text = "\t".join(str(v) for v in values)
        self._copy_and_report(text, "已复制整行模型信息。")

    def _on_namelist_right_click(self, event) -> None:
        index = self.name_list.nearest(event.y)
        if 0 <= index < self.name_list.size():
            self.name_list.selection_clear(0, "end")
            self.name_list.selection_set(index)
            self.name_list.activate(index)
        try:
            self.namelist_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.namelist_menu.grab_release()

    def _copy_name_list_selected(self) -> None:
        sel = self.name_list.curselection()
        if not sel:
            return
        name = self.name_list.get(sel[0]).strip()
        self._copy_and_report(name, f"已复制模型名称：{name}")

    def _copy_and_report(self, text: str, report: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.bus.push("ok", report)

    # ------------------------------------------------------------------
    # 日志面板
    # ------------------------------------------------------------------

    def _build_log_tab(self) -> None:
        from tkinter import scrolledtext
        self.log = scrolledtext.ScrolledText(
            self.tab_log, wrap="none", bg="#14141a", fg="#d4d4d4",
            insertbackground="#d4d4d4", font=("Consolas", 10), relief="flat",
            state="disabled", cursor="hand2")
        self.log.pack(fill="both", expand=True)
        for level, color in LOG_COLORS.items():
            self.log.tag_config(level, foreground=color)
        self.log.tag_config("TS", foreground="#5a6472")
        # 行内文字区 tag：双击查看完整详情
        self.log.tag_config("DETAIL", underline=False)
        self.log.tag_bind("DETAIL", "<Double-Button-1>", self._on_log_double_click)

    # ------------------------------------------------------------------
    # 日志双击详情
    # ------------------------------------------------------------------

    def _on_log_double_click(self, event) -> None:
        """双击日志行：在唯一详情窗口中切换显示该行的完整结构化信息。"""
        try:
            index = self.log.index(f"@{event.x},{event.y}")
        except self.tk.TclError:
            return
        line_num = int(index.split(".")[0])
        try:
            record = self._log_records[line_num - 1]
        except IndexError:
            # 兜底：记录被裁剪/清空时，退化为显示该行纯文本
            try:
                text = self.log.get(f"{line_num}.0", f"{line_num}.end").rstrip("\n")
            except self.tk.TclError:
                return
            if not text.strip():
                return
            record = {"seq": "?", "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                      "level": "server", "raw_text": text, "line": text,
                      "detail": None}
        self._show_log_detail(record)

    # -- 地址与复制 --------------------------------------------------------

    def _on_addr_right_click(self, event) -> None:
        """主界面地址栏右键：选择要复制的 HTTP 地址。"""
        try:
            self.addr_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.addr_menu.grab_release()

    def _addresses(self) -> dict[str, str]:
        """当前服务的全部可调用地址（随绑定地址/端口动态变化）。"""
        host = getattr(srv.SETTINGS, "host", "127.0.0.1")
        port = getattr(srv.SETTINGS, "port", 8788)
        base = f"http://{host}:{port}"
        return {
            "base": base,
            "chat": f"{base}/v1/chat/completions",
            "models": f"{base}/v1/models",
            "catalog": f"{base}/v1/models/catalog",
            "health": f"{base}/health",
            "version": f"{base}/version",
        }

    def _copy_value(self, text: str, report: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.bus.push("ok", report)

    def _copy_address(self, key: str) -> None:
        labels = {"base": "base_url", "chat": "对话补全地址", "models": "模型清单地址",
                  "catalog": "模型总览地址", "health": "健康检查地址",
                  "version": "版本信息地址"}
        url = self._addresses().get(key, "")
        self._copy_value(url, f"已复制{labels.get(key, key)}：{url}")

    def _curl_command(self) -> str:
        payload = json.dumps(
            {"model": "auto", "messages": [{"role": "user", "content": "你好"}]},
            ensure_ascii=False)
        return (f"curl -X POST {self._addresses()['chat']} "
                f"-H 'Content-Type: application/json' -d '{payload}'")

    # -- 详情文本生成 ------------------------------------------------------

    @staticmethod
    def _fmt_value(value: Any) -> str:
        if value is None or value == "":
            return "（无）"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False, indent=2)
        return str(value)

    def _format_detail(self, record: dict[str, Any]) -> list[tuple[str, str]]:
        """把一条记录展开成分区文本片段 [(text, tag), ...]。

        请求类日志会展示：概览 / 请求头 / 请求体 / 响应 / 错误 / 服务地址；
        普通运行日志也会展示原文、级别、时间与当前服务环境，不再只有一行字。
        """
        parts: list[tuple[str, str]] = []

        def sec(title: str) -> None:
            parts.append((f"\n━━━ {title} ━━━\n", "sec"))

        def kv(key: str, value: Any, tag: str = "v") -> None:
            parts.append((f"  {key:<18}: ", "k"))
            parts.append((self._fmt_value(value) + "\n", tag))

        def block(text: str, tag: str = "raw") -> None:
            parts.append((text.rstrip() + "\n", tag))

        raw_detail = record.get("detail")
        ctx = raw_detail if isinstance(raw_detail, dict) else {}
        addrs = self._addresses()
        is_http = ctx.get("kind") == "http_request"

        parts.append(("日志详细信息\n", "sec"))
        kv("日志编号", f"#{record.get('seq')}")
        kv("记录时间", record.get("ts"))
        kv("级别", record.get("level"))
        kv("类型", "HTTP 请求" if is_http else "服务端运行日志")

        sec("① 日志原文（完整，未截断）")
        block(record.get("raw_text") or record.get("line") or "", "raw")
        kv("面板显示行", record.get("line"), "dim")

        if is_http:
            sec("② 请求概览")
            kv("开始时间", ctx.get("start_iso"))
            kv("结束时间", ctx.get("end_iso"))
            kv("耗时", f"{ctx.get('duration_ms')} ms")
            status = ctx.get("status")
            if status:
                ok = 200 <= status < 300
                kv("HTTP 状态", f"{status} {'成功' if ok else '非 2xx'}",
                   "ok" if ok else "err")
            else:
                kv("HTTP 状态", "（未记录，可能客户端提前断开）", "dim")
            kv("方法", ctx.get("method"))
            kv("请求路径", ctx.get("path"))
            kv("查询串", ctx.get("query") or "（无）")
            kv("完整 URL", ctx.get("full_url") or addrs["chat"])
            kv("客户端", ctx.get("client"))
            kv("请求体字节", ctx.get("request_bytes"))
            kv("流式响应", bool(ctx.get("stream")))
            req_model = (ctx.get("request") or {}).get("model") or "（未提供）"
            kv("请求模型", req_model)
            kv("模型标注", ctx.get("model_label") or "（无）")
            kv("服务版本", ctx.get("service"))
            kv("绑定地址", ctx.get("bind"))

            sec("③ 请求头（Authorization / API Key / Cookie 已脱敏）")
            headers = ctx.get("headers") or {}
            if isinstance(headers, dict) and headers:
                for k, v in headers.items():
                    kv(k, v, "dim" if "脱敏" in str(v) else "v")
            else:
                parts.append(("  （本次请求未采集到请求头）\n", "dim"))

            sec("④ 请求体")
            req = ctx.get("request") or {}
            if isinstance(req, dict) and req:
                for key in ("model", "stream", "temperature", "top_p", "max_tokens",
                            "message_count", "tools_count", "bytes"):
                    if key in req:
                        kv(key, req[key])
                msgs = req.get("messages")
                if isinstance(msgs, list) and msgs:
                    parts.append(("  消息内容：\n", "k"))
                    for m in msgs:
                        parts.append((f"    [{m.get('index')}] {m.get('role')}: ", "k"))
                        parts.append((f"{m.get('content')}\n", "raw"))
                if req.get("messages_omitted"):
                    parts.append((f"    … 其余 {req['messages_omitted']} 条消息已省略\n", "dim"))
                if req.get("tools"):
                    kv("工具函数", req["tools"])
                if req.get("prompt"):
                    kv("prompt", req["prompt"])
                if req.get("parse_error"):
                    kv("JSON 解析错误", req["parse_error"], "err")
                if req.get("note"):
                    kv("说明", req["note"])
                parts.append(("  原始请求体 JSON：\n", "k"))
                block(req.get("raw_json") or "（无）")
            else:
                parts.append(("  （本次请求无请求体，或为 GET 请求）\n", "dim"))

            sec("⑤ 响应")
            resp = ctx.get("response") or {}
            if isinstance(resp, dict) and resp:
                for key in ("bytes", "chunks", "object", "id", "model", "created",
                            "finish_reason", "data_count", "upstream_port", "upstream_ok"):
                    if key in resp:
                        kv(key, resp[key])
                if resp.get("usage"):
                    kv("usage", resp["usage"])
                for label, key in (("回复内容", "content"), ("回复文本", "text"),
                                   ("思维链", "reasoning_content")):
                    if resp.get(key):
                        parts.append((f"  {label}：\n", "k"))
                        block(str(resp[key]), "raw")
                if resp.get("models_preview"):
                    kv("模型 ID 预览", resp["models_preview"])
                if resp.get("tool_calls"):
                    kv("tool_calls", resp["tool_calls"])
                if resp.get("error"):
                    kv("错误对象", resp["error"], "err")
                if resp.get("note"):
                    kv("说明", resp["note"])
                if resp.get("raw_json"):
                    parts.append(("  原始响应 JSON：\n", "k"))
                    block(resp["raw_json"])
            else:
                parts.append(("  （未采集到响应体，如客户端提前断开）\n", "dim"))

            sec("⑥ 错误详情")
            err = ctx.get("error")
            if isinstance(err, dict) and err:
                kv("异常类型", err.get("type"), "err")
                kv("异常消息", err.get("message"), "err")
                kv("HTTP 状态", err.get("http_status"), "err")
                kv("错误码", err.get("code"), "err")
                if err.get("traceback"):
                    parts.append(("  调用堆栈：\n", "k"))
                    block(err["traceback"], "err")
            else:
                parts.append(("  本次请求未发生异常。\n", "ok"))
        else:
            sec("② 说明")
            parts.append(("  本条为服务端运行日志（启动横幅 / 界面操作 / 模型加载 /\n"
                          "  健康检查等），不含 HTTP 请求上下文。\n"
                          "  下方仍展示当前服务环境与全部可调用地址。\n", "dim"))

        sec("⑦ 服务与地址（下方按钮可一键复制）")
        for key, label in (("base", "base_url"), ("chat", "对话补全"),
                           ("models", "模型清单"), ("catalog", "模型总览"),
                           ("health", "健康检查"), ("version", "版本信息")):
            kv(label, addrs[key])
        kv("上游端口文件", ctx.get("upstream_port_file") or "（未提供）")
        kv("鉴权", "已启用" if ctx.get("auth_enabled") else "未启用（默认只绑回环地址）")
        kv("CORS", ctx.get("cors_allow_origin") or "（关闭）")
        kv("服务状态", "运行中" if self.running else "未运行")
        kv("累计请求", self._request_count)
        kv("累计错误", self._error_count)
        kv("面板行数上限", f"{self.MAX_LOG_LINES} 行，超出自动删除最旧行")

        sec("⑧ 操作提示")
        parts.append(("  双击任意其它日志行，本窗口内容会直接切换（始终只保留一个详情窗口）。\n"
                      "  敏感请求头已自动脱敏；长文本按上限截断，原始长度已标注。\n", "dim"))
        return parts

    # -- 唯一详情窗口 ------------------------------------------------------

    def _build_detail_window(self):
        tk = self.tk
        top = tk.Toplevel(self.root)
        top.geometry("960x680")
        top.minsize(720, 440)
        top.configure(bg="#1e1e24")
        self._detail_win = top
        self._top_windows.add(top)

        tk.Label(top, text="日志详细信息（双击任意日志行可在本窗口切换）",
                 bg="#1e1e24", fg="#e6e6e6", anchor="w",
                 font=("Microsoft YaHei UI", 11, "bold")).pack(
                     fill="x", padx=14, pady=(12, 2))
        self._detail_subtitle = tk.Label(top, text="", bg="#1e1e24", fg="#8b98a9",
                                         anchor="w", font=("Consolas", 9))
        self._detail_subtitle.pack(fill="x", padx=14, pady=(0, 8))

        from tkinter import scrolledtext
        box = scrolledtext.ScrolledText(
            top, wrap="word", bg="#14141a", fg="#e6e6e6",
            insertbackground="#d4d4d4", font=("Consolas", 10), relief="flat")
        box.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        for tag, color in (("sec", "#9fd3ff"), ("k", "#8b98a9"),
                           ("v", "#e6e6e6"), ("dim", "#6b7684"),
                           ("raw", "#c9a4ff"), ("err", "#f26b5e"),
                           ("ok", "#4ec9a0")):
            box.tag_config(tag, foreground=color)
        box.configure(state="disabled")
        self._detail_box = box

        bar = tk.Frame(top, bg="#1e1e24")
        bar.pack(fill="x", padx=14, pady=(0, 12))

        def mkbtn(text: str, cmd) -> None:
            tk.Button(bar, text=text, bg="#252530", fg="#9fd3ff", relief="flat",
                      activebackground="#30303a", font=("Microsoft YaHei UI", 9),
                      command=cmd).pack(side="left", padx=(0, 6))

        mkbtn("复制全部详情", self._copy_current_detail)
        mkbtn("复制日志原文", self._copy_current_raw)
        mkbtn("复制对话补全地址", lambda: self._copy_address("chat"))
        mkbtn("复制 curl 命令", self._copy_current_curl)
        tk.Button(bar, text="关闭", bg="#252530", fg="#e6e6e6", relief="flat",
                  activebackground="#30303a", font=("Microsoft YaHei UI", 9),
                  command=self._close_detail).pack(side="right")
        top.protocol("WM_DELETE_WINDOW", self._close_detail)
        return top

    def _show_log_detail(self, record: dict[str, Any]) -> None:
        """复用同一个 Toplevel 窗口；已存在时只刷新内容并置顶，绝不新建第二个。"""
        tk = self.tk
        self._detail_current = record
        win = self._detail_win
        alive = False
        if win is not None:
            try:
                alive = bool(win.winfo_exists())
            except tk.TclError:
                alive = False
        if not alive:
            win = self._build_detail_window()

        box = self._detail_box
        box.configure(state="normal")
        box.delete("1.0", "end")
        for text, tag in self._format_detail(record):
            box.insert("end", text, tag)
        box.configure(state="disabled")
        box.yview("1.0")
        win.title(f"日志详细信息  #{record.get('seq', '?')}  {record.get('ts', '')}")
        try:
            self._detail_subtitle.configure(
                text=f"{record.get('ts', '')}   [{record.get('level', '')}]   "
                     f"{'HTTP 请求详情' if isinstance(record.get('detail'), dict) else '运行日志'}")
            win.lift()
            win.focus_force()
        except tk.TclError:
            pass

    def _close_detail(self) -> None:
        win = self._detail_win
        if win is not None:
            try:
                win.destroy()
            except self.tk.TclError:
                pass
            self._top_windows.discard(win)
        self._detail_win = None
        self._detail_box = None
        self._detail_current = None

    def _copy_current_detail(self) -> None:
        rec = self._detail_current
        if not rec:
            return
        text = "".join(seg for seg, _ in self._format_detail(rec))
        self._copy_value(text, f"已复制日志 #{rec.get('seq')} 的全部详情。")

    def _copy_current_raw(self) -> None:
        rec = self._detail_current
        if not rec:
            return
        self._copy_value(rec.get("raw_text") or rec.get("line") or "",
                         f"已复制日志 #{rec.get('seq')} 的原文。")

    def _copy_current_curl(self) -> None:
        self._copy_value(self._curl_command(), "已复制对话补全 curl 命令。")

    def _close_top(self, top) -> None:
        try:
            top.destroy()
        except self.tk.TclError:
            pass
        self._top_windows.discard(top)

    def _copy_text(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.bus.push("ok", "已复制日志内容到剪贴板。")

    # ------------------------------------------------------------------
    # 事件泵
    # ------------------------------------------------------------------

    def _schedule_pump(self) -> None:
        self.root.after(120, self._pump)

    def _call_in_ui(self, fn, *args, **kwargs) -> None:
        """线程安全 UI 调度（v1.7.2）：工作线程调用，主线程 _pump 执行。

        禁止在工作线程直接调用 root.after（Tk 非线程安全，可能抛异常或死锁）。
        兼容测试里用 __new__ 构造、未跑 __init__ 的实例：队列缺失时懒创建。
        """
        q = getattr(self, "_ui_calls", None)
        if q is None:
            q = queue.Queue()
            self._ui_calls = q
        q.put((fn, args, kwargs))

    def _pump(self) -> None:
        # 先执行工作线程投递的 UI 回调（服务启停/模型渲染/状态更新）
        q = getattr(self, "_ui_calls", None)
        if q is not None:
            while True:
                try:
                    fn, args, kwargs = q.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn(*args, **kwargs)
                except Exception as exc:  # noqa: BLE001
                    self.bus.push("error", f"界面回调异常：{type(exc).__name__}: {exc}")
        for ev in self.bus.drain():
            self._append_log(ev)
        self._schedule_pump()

    #: 日志面板最大显示行数，超出部分自动删除最旧行
    MAX_LOG_LINES = 2000

    def _append_log(self, ev: LogEvent) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        prefix = f"{ts} "
        # 一条事件严格对应面板一行：把正文内换行转义（错误堆栈等），
        # 原始多行文本仍保存在记录里，双击详情窗口会完整展示。
        display_text = ev.text.replace("\r", "").replace("\n", "\\n")
        if self._logfh:
            try:
                self._logfh.write(prefix + display_text + "\n")
            except (OSError, ValueError):
                # v1.7.3：退出流程已关闭 _logfh，而已排队的 Tk 回调仍会进 _pump，
                # 写 closed file 抛 ValueError 会在 _schedule_pump 之前中断 UI 泵，
                # 令 _call_in_ui 队列（含托盘菜单回调）再无响应。置空后静默降级。
                self._logfh = None
        # 统计
        if ev.level == "request":
            self._request_count += 1
        elif ev.level == "error":
            self._error_count += 1
        tag = ev.level if ev.level in LOG_COLORS else "server"
        self._detail_seq += 1
        self._log_records.append({
            "seq": self._detail_seq,
            "ts": ts,
            "level": tag,
            "raw_text": ev.text,
            "line": prefix + display_text,
            "detail": ev.detail,
        })
        self.log.configure(state="normal")
        self.log.insert("end", prefix, "TS")
        # 行内容绑定 DETAIL tag：双击可查看该行的结构化完整信息
        self.log.insert("end", display_text + "\n", (tag, "DETAIL"))
        self._trim_log_lines()
        self.log.configure(state="disabled")
        self.log.see("end")
        self._log_count += 1
        if self._log_count % 5 == 0:
            self._update_counts()

    def _trim_log_lines(self) -> None:
        """行数超过 MAX_LOG_LINES 时，从头删除最旧的行，并同步裁剪详情记录。"""
        line_count = int(self.log.index("end-1c").split(".")[0])
        if line_count <= self.MAX_LOG_LINES:
            return
        drop = line_count - self.MAX_LOG_LINES
        self.log.delete("1.0", f"{drop + 1}.0")
        for _ in range(drop):
            if self._log_records:
                self._log_records.popleft()

    def _update_counts(self) -> None:
        self.count_var.set(f"请求 {self._request_count} · "
                           f"错误 {self._error_count} · 日志 {self._log_count}")

    # ------------------------------------------------------------------
    # 服务启停
    # ------------------------------------------------------------------

    def on_start(self) -> None:
        if self.running:
            self.bus.push("ui", "服务已在运行。")
            return
        self.bus.push("ui", "用户操作：启动服务")
        threading.Thread(target=self._start_worker, daemon=True).start()

    def _start_worker(self) -> None:
        try:
            self.httpd = srv.create_server(self.args)
        except (OSError, ValueError) as exc:
            self.bus.push("error", f"启动失败（端口可能被占用）：{exc}")
            self._call_in_ui(lambda: self.state_var.set("服务：启动失败"))
            return
        except Exception as exc:  # noqa: BLE001
            # v1.7.2：工作线程任何异常都不能静默死掉（否则界面停在「未启动」无提示）
            self.bus.push("error", f"启动异常：{type(exc).__name__}: {exc}")
            self._call_in_ui(lambda: self.state_var.set("服务：启动失败"))
            return
        srv.print_banner(srv.SETTINGS)
        srv.start_watchdog(srv.SETTINGS)
        host, port = srv.SETTINGS.host, srv.SETTINGS.port
        self._call_in_ui(lambda: self.state_var.set(f"服务：运行中 {host}:{port}"))
        self._call_in_ui(lambda: self.addr_var.set(
            f"对话补全 http://{host}:{port}/v1/chat/completions    "
            f"模型清单 http://{host}:{port}/v1/models    "
            f"模型总览 http://{host}:{port}/v1/models/catalog    "
            f"〔左键复制对话补全地址 · 右键复制其它地址〕"))
        self.running = True
        self.server_thread = threading.Thread(target=self._serve_loop, daemon=True)
        self.server_thread.start()
        # 模型清单加载由主线程 _pump 执行，避免工作线程调 root.after
        self._call_in_ui(self.on_refresh_models)

    def _serve_loop(self) -> None:
        try:
            self.httpd.serve_forever()
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"服务循环异常：{type(exc).__name__}: {exc}")
        finally:
            self.running = False
            self.bus.push("info", "服务循环已退出。")
            self._call_in_ui(lambda: self.state_var.set("服务：已停止"))

    def on_stop(self) -> None:
        if not self.httpd or not self.running:
            self.bus.push("info", "服务未在运行。")
            return
        self.bus.push("ui", "用户操作：停止服务")
        threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self) -> None:
        try:
            srv.stop_watchdog()
            self.httpd.shutdown()
            self.httpd.server_close()
            srv.log("服务已停止。")
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"停止异常：{exc}")

    # ------------------------------------------------------------------
    # 健康检查
    # ------------------------------------------------------------------

    def on_health(self) -> None:
        self.bus.push("ui", "用户操作：健康检查")
        threading.Thread(target=self._health_worker, daemon=True).start()

    def _health_worker(self) -> None:
        base = f"http://{srv.SETTINGS.host}:{srv.SETTINGS.port}"
        try:
            with urllib.request.urlopen(f"{base}/ready", timeout=5) as resp:
                obj = json.loads(resp.read().decode("utf-8"))
            srv.log(f"就绪探测 OK：{obj.get('server')} v{obj.get('version')}")
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"就绪探测失败：{exc}")
            return
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=60) as resp:
                h = json.loads(resp.read().decode("utf-8"))
            up = h.get("upstream") or {}
            ep = up.get("endpoint") or {}
            if h.get("status") == "ok":
                srv.log(f"健康检查通过：上游端口 {ep.get('port')}（{ep.get('source')}），"
                        f"路由模型 {up.get('probeRoutedModel')}")
            else:
                self.bus.push("error", f"健康检查未通过：{json.dumps(h, ensure_ascii=False)[:200]}")
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"健康检查失败：{exc}")

    # ------------------------------------------------------------------
    # 模型清单
    # ------------------------------------------------------------------

    def on_refresh_models(self) -> None:
        self.bus.push("info", "正在加载模型清单…")
        threading.Thread(target=self._load_models_worker, daemon=True).start()

    def _load_models_worker(self) -> None:
        try:
            import mw_upstream as upstream
            import openai_protocol as proto

            providers = upstream.load_providers()
            listing = proto.build_model_list(providers)
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"加载模型清单失败：{exc}")
            return

        self._call_in_ui(lambda: self._render_models(providers, listing))

    def _render_models(self, providers, listing) -> None:
        self.prov_tree.delete(*self.prov_tree.get_children())
        self.model_tree.delete(*self.model_tree.get_children())
        self.name_list.delete(0, "end")

        total_models = 0
        for p in providers:
            info_map = getattr(p, "info_map", {}) or {}
            count = len(p.models)
            total_models += count
            self.prov_tree.insert("", "end", values=(
                p.provider_id, p.display_name, count, p.default_model,
                getattr(p, "base_url", "")))
            for m in p.models:
                info = info_map.get(m)
                modal = ",".join(getattr(info, "input_modalities", ()) or ("text",))
                ctx = getattr(info, "context", 0) or 0
                out = getattr(info, "output_limit", 0) or 0
                is_default = "是" if m == p.default_model else ""
                self.model_tree.insert("", "end", values=(
                    f"{p.provider_id}/{m}",
                    getattr(info, "display_name", "") or m,
                    f"{p.provider_id}（{p.display_name}）",
                    ctx, out, modal, is_default))
                self.name_list.insert("end", f"  {m}")

        entries = listing.get("data", [])
        self.model_summary.set(
            f"共 {len(providers)} 个服务商，{total_models} 个模型，"
            f"{len(entries)} 条可调用条目（含便捷别名）")
        self.bus.push("ok", f"模型清单已加载：{len(providers)} 个服务商 / "
                            f"{total_models} 个模型 / {len(entries)} 条可调用条目")
        for p in providers:
            self.bus.push("info", f"  {p.provider_id}（{p.display_name}）: "
                                  f"{', '.join(p.models)}")

    def on_copy_models(self) -> None:
        names = [self.name_list.get(i) .strip()
                 for i in range(self.name_list.size())]
        text = "\n".join(names)
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.bus.push("ok", f"已复制 {len(names)} 个模型名称到剪贴板。")

    def on_copy_selected_model(self) -> None:
        sel = self.model_tree.selection()
        if not sel:
            return
        mid = self.model_tree.item(sel[0], "values")[0]
        self.root.clipboard_clear()
        self.root.clipboard_append(mid)
        self.bus.push("ok", f"已复制模型 ID：{mid}")

    # ------------------------------------------------------------------
    # 日志控制
    # ------------------------------------------------------------------

    def on_clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self._log_records.clear()
        self._log_count = 0
        self._update_counts()
        self.bus.push("ui", "日志面板已清空（详情记录同步清空）。")

    def on_save_log(self) -> None:
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(
            defaultextension=".log", initialfile="mobilework-server.log",
            filetypes=[("日志文件", "*.log"), ("文本", "*.txt"), ("全部", "*.*")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(self.log.get("1.0", "end"))
            self.bus.push("ok", f"日志已保存：{path}")
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"保存失败：{exc}")

    # ------------------------------------------------------------------
    # 系统托盘
    # ------------------------------------------------------------------

    #: 开机自启注册表项名（HKCU\...\Run），仅影响当前用户、无需管理员
    AUTOSTART_RUN_NAME = "MobileWorkOpenAIAPI"

    def _autostart_command(self) -> str:
        """开机自启命令行：优先 exe（打包后），否则当前 python + server_gui.py。"""
        exe = os.path.normpath(sys.executable)
        if getattr(sys, "frozen", False):  # PyInstaller 单文件
            cmd = f'"{exe}"'
        else:
            script = os.path.join(ROOT_DIR, "server_gui.py")
            cmd = f'"{exe}" "{script}" --gui'
        return cmd

    def _is_autostart_enabled(self) -> bool:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Run",
                                0, winreg.KEY_READ) as key:
                winreg.QueryValueEx(key, self.AUTOSTART_RUN_NAME)
            return True
        except OSError:
            return False

    def set_autostart(self, enable: bool) -> None:
        """写入/删除 HKCU 启动项（无需管理员权限）。"""
        try:
            import winreg
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path)
            try:
                if enable:
                    winreg.SetValueEx(key, self.AUTOSTART_RUN_NAME, 0,
                                      winreg.REG_SZ, self._autostart_command())
                else:
                    try:
                        winreg.DeleteValue(key, self.AUTOSTART_RUN_NAME)
                    except FileNotFoundError:
                        pass
            finally:
                winreg.CloseKey(key)
            self.bus.push("ok", ("已启用开机自启动。" if enable
                                 else "已关闭开机自启动。"))
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"设置开机自启失败：{exc}")

    def toggle_autostart(self) -> None:
        self.set_autostart(not self._is_autostart_enabled())

    def _init_tray(self) -> None:
        """创建系统托盘图标；失败时降级为经典关闭行为。"""
        try:
            import pystray
            from pystray import MenuItem
        except ModuleNotFoundError as exc:
            # v1.7.3：打包环境缺依赖时明确区分「未随 exe 打包」与「依赖内部异常」，
            # 避免像 v1.7.2 那样把缺包静默降级成 info 级「未安装 pystray」难以定位。
            self.bus.push("error", f"托盘依赖缺失（{getattr(exc, 'name', '?')}）：pystray 未随 exe 打包，"
                                  "托盘不可用（关闭窗口将直接退出）；请检查打包环境是否含 pystray。")
            self.tray_enabled = False
            return
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"托盘依赖加载异常：{type(exc).__name__}: {exc}，托盘不可用。")
            self.tray_enabled = False
            return
        image = load_tray_image(32)
        if image is None:
            self.bus.push("info", "托盘图标资源缺失，托盘不可用。")
            self.tray_enabled = False
            return

        # v1.7.2：托盘回调运行在 pystray 线程，所有触碰 Tk 的操作都投递到主线程执行
        def _show_window(_icon=None, _item=None) -> None:
            self._call_in_ui(self.show_window)

        def _toggle_autostart(icon, item) -> None:
            self._call_in_ui(self.toggle_autostart)

        def _exit_app(_icon=None, _item=None) -> None:
            self._call_in_ui(self.quit_app)

        menu = pystray.Menu(
            MenuItem("显示主界面", _show_window, default=True),
            MenuItem("开机自启", _toggle_autostart,
                     checked=lambda item: self._is_autostart_enabled()),
            MenuItem("退出服务", _exit_app),
        )
        try:
            self.tray_icon = pystray.Icon(
                "MobileWorkOpenAIAPI", image, "MobileWork OpenAI 兼容服务",
                menu=menu)
            self.tray_enabled = True
            self.bus.push("ok", "系统托盘已就绪：关闭/最小化窗口将隐藏到托盘。")
            threading.Thread(target=self.tray_icon.run, daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"托盘初始化失败：{exc}")
            self.tray_enabled = False

    def _on_minimize_hide(self, event) -> None:
        """窗口最小化（Unmap）时：若托盘可用则隐藏窗口，否则放行。"""
        if not self.tray_enabled:
            return
        # 仅当窗口确实被最小化/隐藏（而非 iconify 期间的状态切换）才拦截
        try:
            if self.root.state() == "iconic":
                self.root.withdraw()
        except Exception:  # noqa: BLE001
            pass

    def show_window(self) -> None:
        """从托盘恢复主窗口：显示、置顶、恢复大小。"""
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.focus_force()
        except Exception:  # noqa: BLE001
            pass

    def quit_app(self) -> None:
        """托盘「退出服务」：真正退出进程（先停服务，再销毁窗口与托盘）。"""
        self.bus.push("ui", "用户从托盘选择「退出服务」，正在退出…")
        try:
            srv.stop_watchdog()
            if self.httpd and self.running:
                self.httpd.shutdown()
                self.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        if self._logfh:
            try:
                self._logfh.close()
            except OSError:
                pass
        try:
            import detail_log
            detail_log.close()
        except Exception:  # noqa: BLE001
            pass
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.root.after(200, self.root.destroy)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # 收尾
    # ------------------------------------------------------------------

    def on_close(self) -> None:
        # 托盘可用：关闭窗口 = 隐藏到托盘，服务继续保持运行
        if self.tray_enabled:
            self.bus.push("ui", "窗口已隐藏到系统托盘（服务继续运行）。")
            try:
                self.root.withdraw()
            except Exception:  # noqa: BLE001
                pass
            return
        self.bus.push("ui", "关闭窗口，正在停止服务…")
        try:
            if self.httpd and self.running:
                self.httpd.shutdown()
                self.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        try:
            import detail_log
            detail_log.close()
        except Exception:  # noqa: BLE001
            pass
        if self._logfh:
            try:
                self._logfh.close()
            except OSError:
                pass
        self.root.after(300, self.root.destroy)

    def run(self) -> None:
        srv.log("═" * 60)
        srv.log(f"MobileWork OpenAI 兼容服务端（GUI 模式）已启动  v{self._app_version()}")
        srv.log(f"绑定地址：{srv.SETTINGS.host}:{srv.SETTINGS.port}")
        srv.log("═" * 60)
        self.root.mainloop()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def run_gui(args: argparse.Namespace) -> int:
    """由 server.main(--gui) 调用。"""
    if not hasattr(args, "logfile"):
        args.logfile = None
    # 提前解析配置（绑定地址、端口），供界面显示；服务在点启动时才真正监听
    srv.SETTINGS = srv.build_settings(args)
    app = ServerGui(args)
    app.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = srv.build_parser()
    parser.add_argument("--logfile", help="把界面日志同步写入该文件")
    args = parser.parse_args(argv)
    return run_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
