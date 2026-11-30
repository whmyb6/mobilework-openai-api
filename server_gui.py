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
import queue
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

ROOT_DIR = __import__("os").path.dirname(__import__("os").path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import server as srv  # noqa: E402

# ---------------------------------------------------------------------------
# 日志事件
# ---------------------------------------------------------------------------


@dataclass
class LogEvent:
    level: str
    text: str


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

    def push(self, level: str, text: str) -> None:
        ev = LogEvent(level, text)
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
        self._log_count = 0
        self._request_count = 0
        self._error_count = 0
        self._logfh = None

        if getattr(args, "logfile", None):
            try:
                self._logfh = open(args.logfile, "w", encoding="utf-8", buffering=1)
            except OSError:
                self._logfh = None

        # 接管 server 模块的日志输出
        srv.set_log_sink(self._sink)

        self._build_window()
        self._schedule_pump()

        # 自动启动服务
        self.root.after(300, self.on_start)

    # ------------------------------------------------------------------
    # 日志接入
    # ------------------------------------------------------------------

    def _sink(self, level: str, text: str) -> None:
        """server.log() 的接收器：按内容分级后投入队列。"""
        lvl = level
        if "(404" in text or " 4" in text[:40] or " 5" in text[:40]:
            pass
        if " 5" in text or "错误" in text or "Traceback" in text or "Error" in text:
            lvl = "error"
        elif "GET " in text or "POST " in text:
            lvl = "request"
        self.bus.push(lvl, text)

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
        ttk.Button(bar, text="清空日志", command=self.on_clear_log).pack(side="left", padx=4)
        ttk.Button(bar, text="保存日志", command=self.on_save_log).pack(side="left", padx=6)

        # 地址提示
        self.addr_var = tk.StringVar(value="")
        tk.Label(self.root, textvariable=self.addr_var, bg="#1e1e24", fg="#7aa2f7",
                 font=("Consolas", 9), anchor="w").pack(fill="x", padx=14)

        # 标签页
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(4, 10))
        self.tab_models = ttk.Frame(self.nb, padding=6)
        self.tab_log = ttk.Frame(self.nb, padding=6)
        self.nb.add(self.tab_models, text="模型清单")
        self.nb.add(self.tab_log, text="工作日志")

        self._build_models_tab()
        self._build_log_tab()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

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
        getattr(self, "_top_windows", set()).add(top)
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
        """双击日志正文：弹出窗口显示该条日志的完整信息。"""
        try:
            index = self.log.index(f"@{event.x},{event.y}")
        except self.tk.TclError:
            return
        # 获取所在行的完整文本（含时间戳前缀）
        line_num = index.split(".")[0]
        line_start = f"{line_num}.0"
        line_end = f"{line_num}.end"
        try:
            full_text = self.log.get(line_start, line_end).rstrip("\n")
        except self.tk.TclError:
            return
        if not full_text.strip():
            return
        self._show_log_detail(full_text)

    def _show_log_detail(self, text: str) -> None:
        tk = self.tk
        top = tk.Toplevel(self.root)
        top.title("日志详细信息")
        top.geometry("760x360")
        top.minsize(560, 240)
        top.configure(bg="#1e1e24")
        self._top_windows = getattr(self, "_top_windows", set())
        self._top_windows.add(top)
        top.protocol("WM_DELETE_WINDOW", lambda: self._close_top(top))

        from tkinter import scrolledtext
        head = tk.Label(top, text="双击来源行（完整内容）：", bg="#1e1e24",
                        fg="#8b98a9", font=("Microsoft YaHei UI", 10), anchor="w")
        head.pack(fill="x", padx=12, pady=(10, 4))
        box = scrolledtext.ScrolledText(
            top, wrap="word", bg="#14141a", fg="#e6e6e6",
            insertbackground="#d4d4d4", font=("Consolas", 11), relief="flat")
        box.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        box.insert("1.0", text)
        box.configure(state="disabled")
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        btn = tk.Button(top, text="复制内容", bg="#252530", fg="#9fd3ff",
                        relief="flat", activebackground="#30303a",
                        font=("Microsoft YaHei UI", 9),
                        command=lambda: self._copy_text(text))
        btn.pack(anchor="e", padx=12, pady=(0, 10))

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

    def _pump(self) -> None:
        for ev in self.bus.drain():
            self._append_log(ev)
        self._schedule_pump()

    #: 日志面板最大显示行数，超出部分自动删除最旧行
    MAX_LOG_LINES = 2000

    def _append_log(self, ev: LogEvent) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        prefix = f"{ts} "
        if self._logfh:
            try:
                self._logfh.write(prefix + ev.text + "\n")
            except OSError:
                pass
        # 统计
        if ev.level == "request":
            self._request_count += 1
        elif ev.level == "error":
            self._error_count += 1
        self.log.configure(state="normal")
        self.log.insert("end", prefix, "TS")
        tag = ev.level if ev.level in LOG_COLORS else "server"
        # 行内容关联到"完整详情"tag：双击可查看（index 记录行首，end 是文字范围）
        self.log.insert("end", ev.text + "\n", (tag, "DETAIL"))
        self._trim_log_lines()
        self.log.configure(state="disabled")
        self.log.see("end")
        self._log_count += 1
        if self._log_count % 5 == 0:
            self._update_counts()

    def _trim_log_lines(self) -> None:
        """行数超过 MAX_LOG_LINES 时，从头删除最旧的行。"""
        line_count = int(self.log.index("end-1c").split(".")[0])
        if line_count <= self.MAX_LOG_LINES:
            return
        delete_to = f"{line_count - self.MAX_LOG_LINES + 1}.0"
        self.log.delete("1.0", delete_to)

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
        except OSError as exc:
            self.bus.push("error", f"启动失败（端口可能被占用）：{exc}")
            self.root.after(0, lambda: self.state_var.set("服务：启动失败"))
            return
        srv.print_banner(srv.SETTINGS)
        host, port = srv.SETTINGS.host, srv.SETTINGS.port
        self.root.after(0, lambda: self.state_var.set(f"服务：运行中 {host}:{port}"))
        self.root.after(0, lambda: self.addr_var.set(
            f"对话补全 http://{host}:{port}/v1/chat/completions    "
            f"模型清单 http://{host}:{port}/v1/models    "
            f"模型总览 http://{host}:{port}/v1/models/catalog"))
        self.running = True
        self.server_thread = threading.Thread(target=self._serve_loop, daemon=True)
        self.server_thread.start()
        self.root.after(600, self.on_refresh_models)

    def _serve_loop(self) -> None:
        try:
            self.httpd.serve_forever()
        except Exception as exc:  # noqa: BLE001
            self.bus.push("error", f"服务循环异常：{type(exc).__name__}: {exc}")
        finally:
            self.running = False
            self.bus.push("info", "服务循环已退出。")
            self.root.after(0, lambda: self.state_var.set("服务：已停止"))

    def on_stop(self) -> None:
        if not self.httpd or not self.running:
            self.bus.push("info", "服务未在运行。")
            return
        self.bus.push("ui", "用户操作：停止服务")
        threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self) -> None:
        try:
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

        self.root.after(0, lambda: self._render_models(providers, listing))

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
        self._log_count = 0
        self._update_counts()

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
    # 收尾
    # ------------------------------------------------------------------

    def on_close(self) -> None:
        self.bus.push("ui", "关闭窗口，正在停止服务…")
        try:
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
