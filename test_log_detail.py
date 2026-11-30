"""结构化日志详情的回归测试（纯标准库，不依赖 tkinter / 不消耗模型算力）。

覆盖：
  1. server.py 对真实 HTTP 请求采集的结构化 detail 字段完整性；
  2. 错误请求（非法 JSON / 参数越界 / 未知路径）的异常与响应详情；
  3. 敏感请求头脱敏；
  4. GUI 日志事件 detail 传递、2000 行上限与详情记录同步裁剪；
  5. 详情文本 8 个分区渲染；
  6. 若环境有 tkinter：验证「双击始终只复用一个详情窗口」。

运行：python test_log_detail.py
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import server as srv  # noqa: E402
import server_gui as sg  # noqa: E402

CAPTURED: list[tuple[str, str, dict | None]] = []


def sink(level: str, text: str, detail: dict | None) -> None:
    CAPTURED.append((level, text, detail))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http(method: str, url: str, body=None, extra_headers=None):
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class FakeText:
    """模拟 tkinter Text 中与日志裁剪相关的行为，使该测试无需 GUI 环境。"""

    def __init__(self) -> None:
        self.content = ""

    def configure(self, **_kw) -> None:
        pass

    def insert(self, _index: str, text: str, _tags=None) -> None:
        self.content += text

    def index(self, what: str) -> str:
        if what == "end-1c":
            return f"{max(self.content.count(chr(10)), 1)}.0"
        return "1.0"

    def delete(self, _start: str, end: str) -> None:
        if end == "end":  # 清空全部（on_clear_log）
            self.content = ""
            return
        drop = int(end.split(".")[0]) - 1
        lines = self.content.splitlines(keepends=True)
        self.content = "".join(lines[drop:])

    def see(self, _index: str) -> None:
        pass

    @property
    def line_count(self) -> int:
        return self.content.count("\n")


class FakeVar:
    def __init__(self) -> None:
        self.value = ""

    def set(self, value: str) -> None:
        self.value = value


def make_fake_app() -> sg.ServerGui:
    app = sg.ServerGui.__new__(sg.ServerGui)
    app.log = FakeText()
    app.bus = sg.Bus()
    app.count_var = FakeVar()
    app._logfh = None
    app._log_count = 0
    app._request_count = 0
    app._error_count = 0
    app._log_records = deque()
    app._detail_seq = 0
    app._top_windows = set()
    app._detail_win = None
    app._detail_box = None
    app._detail_current = None
    app.MAX_LOG_LINES = 2000
    app.running = True
    return app


def test_server_details() -> list[dict]:
    port = free_port()
    srv.SETTINGS = replace(srv.SETTINGS, host="127.0.0.1", port=port)
    srv.Handler.handlers = srv.ApiHandlers(srv.SETTINGS)
    srv.set_log_sink(sink)
    httpd = srv.Server(("127.0.0.1", port), srv.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        status, _ = http("GET", base + "/version")
        assert status == 200, f"/version -> {status}"
        status, _ = http("POST", base + "/v1/chat/completions", b"{not-json",
                         extra_headers={"Authorization": "Bearer super-secret-token"})
        assert status == 400, f"非法 JSON -> {status}"
        status, _ = http("POST", base + "/v1/chat/completions", {
            "model": "auto", "temperature": 0,
            "messages": [{"role": "user", "content": "结构化日志测试内容"}],
        })
        assert status in (400, 502), f"参数越界 -> {status}"
        status, _ = http("GET", base + "/no-such-path")
        assert status == 404, f"未知路径 -> {status}"
        status, _ = http("GET", base + "/ready")
        assert status == 200, f"/ready -> {status}"
        time.sleep(0.3)
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.set_log_sink(None)

    records = [d for _lvl, _txt, d in CAPTURED
               if isinstance(d, dict) and d.get("kind") == "http_request"]
    assert len(records) == 4, f"应记录 4 条请求日志（/ready 不记录），实际 {len(records)}"
    print(f"[OK] 采集到 {len(records)} 条请求结构化详情（/ready 按设计跳过）")

    required = ("method", "path", "full_url", "client", "start_iso", "end_iso",
                "duration_ms", "status", "headers", "service", "bind",
                "log_level", "summary", "response", "model_label")
    for rec in records:
        missing = [k for k in required if k not in rec]
        assert not missing, f"detail 缺字段 {missing}: {rec.get('path')}"
        assert rec["full_url"].startswith(base), rec["full_url"]
        assert rec["status"] in (200, 400, 404, 502), rec["status"]
        assert isinstance(rec["headers"], dict)
        assert "Content-Type" in rec["headers"]
        assert isinstance(rec["response"], dict)
    print("[OK] 全部请求详情含方法/路径/完整URL/客户端/时间/耗时/状态/请求头/响应等字段")

    by_path = {}
    for rec in records:
        by_path.setdefault((rec["method"], rec["path"]), rec)

    get_version = by_path[("GET", "/version")]
    assert get_version["status"] == 200
    assert get_version["response"].get("version") == srv.SERVER_VERSION
    print("[OK] GET /version 详情含响应版本字段")

    bad_json = by_path[("POST", "/v1/chat/completions")]
    # 该 key 有两条 POST，取含 parse_error 的那条
    posts = [r for r in records if r["method"] == "POST"]
    bad_json = next(r for r in posts if (r.get("request") or {}).get("parse_error"))
    assert bad_json["request"]["raw_json"].startswith("{not-json")
    assert bad_json["error"]["type"] == "ApiError"
    assert bad_json["error"]["http_status"] == 400
    assert bad_json["log_level"] == "error"
    assert bad_json["headers"]["Authorization"] == "***（已脱敏）"
    assert "super-secret-token" not in json.dumps(bad_json, ensure_ascii=False)
    print("[OK] 非法 JSON 详情含原始请求体、解析错误、异常类型/状态码；敏感头已脱敏")

    param_err = next(r for r in posts if (r.get("request") or {}).get("messages"))
    msgs = param_err["request"]["messages"]
    assert msgs and msgs[0]["content"] == "结构化日志测试内容"
    assert param_err["request"]["model"] == "auto"
    assert param_err["request"]["raw_json"]
    print("[OK] 参数越界请求详情含完整 messages 内容与原始 JSON")

    not_found = by_path[("GET", "/no-such-path")]
    assert not_found["status"] == 404
    assert not_found["response"].get("error")
    print("[OK] 未知路径详情含 404 响应错误对象")
    return records


def test_gui(records: list[dict]) -> None:
    app = make_fake_app()

    # detail 经 Bus 无损传递
    ev = sg.LogEvent("request", "POST /v1/chat/completions (1ms)", records[0])
    app.bus.push(ev.level, ev.text, ev.detail)
    pulled = app.bus.drain()[0]
    assert pulled.detail is records[0]
    print("[OK] LogEvent / Bus 结构化 detail 无损传递")

    # 一条事件 = 一行显示；含换行的堆栈也不会破坏行号对应关系
    for i in range(2005):
        app._append_log(sg.LogEvent(
            "server" if i % 2 else "request",
            f"第 {i} 行日志\n第二行堆栈" if i == 2000 else f"第 {i} 行日志",
            records[0] if i == 2004 else None))
    assert app.log.line_count == 2000, app.log.line_count
    assert len(app._log_records) == 2000, len(app._log_records)
    assert app._log_records[0]["seq"] == 6, app._log_records[0]["seq"]
    assert app._log_records[-1]["seq"] == 2005
    print("[OK] 面板严格保留 2000 行，详情记录同步裁剪且序号对齐")

    # 双击取第 1 行时拿到的是裁剪后最旧的记录
    first = app._log_records[0]
    assert "第 5 行日志" in first["raw_text"]
    multi = next(r for r in app._log_records if r["seq"] == 2001)
    assert "\n" in multi["raw_text"] and "\\n" in multi["line"]
    print("[OK] 多行日志被压成单行显示，原文完整保留在详情记录中")

    # 详情分区渲染
    detail_text = "".join(t for t, _ in app._format_detail({
        "seq": 2005, "ts": "2026-11-30 21:00:00", "level": "request",
        "raw_text": records[0]["summary"], "line": "前缀 " + records[0]["summary"],
        "detail": records[0],
    }))
    for section in ("日志原文", "请求概览", "请求头", "请求体", "响应",
                    "错误详情", "服务与地址", "操作提示"):
        assert section in detail_text, section
    assert "/v1/chat/completions" in detail_text
    assert len(detail_text) > 1200, len(detail_text)
    print(f"[OK] 详情按 8 个分区渲染，共 {len(detail_text)} 字符（不再只有一行）")

    plain_text = "".join(t for t, _ in app._format_detail({
        "seq": 1, "ts": "2026-11-30 21:00:00", "level": "server",
        "raw_text": "模型清单已加载", "line": "模型清单已加载", "detail": None,
    }))
    assert "服务端运行日志" in plain_text and "服务与地址" in plain_text
    print("[OK] 普通运行日志同样展示原文、级别、时间与服务环境")

    app.on_clear_log()
    assert len(app._log_records) == 0 and app.log.line_count == 0
    print("[OK] 清空日志时详情记录同步清空")

    # 地址与 curl
    addrs = app._addresses()
    assert addrs["chat"].endswith("/v1/chat/completions")
    assert "/v1/models" in addrs["models"]
    assert "curl -X POST" in app._curl_command()
    print("[OK] 全部 HTTP 地址与 curl 命令生成正确")


def test_single_window(records: list[dict]) -> None:
    """可选：有 tkinter 时用真实采集的 detail 验证详情窗口始终只有一个。"""
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        print("[SKIP] 当前 Python 无 tkinter，跳过单窗口交互测试")
        return
    app = make_fake_app()
    root = tk.Tk()
    root.withdraw()
    app.tk = tk
    app.ttk = ttk
    app.root = root
    try:
        rec = {"seq": 1, "ts": "2026-11-30 21:00:00", "level": "request",
               "raw_text": records[0]["summary"],
               "line": "前缀 " + records[0]["summary"],
               "detail": records[0]}
        app._show_log_detail(rec)
        first_win = app._detail_win
        assert first_win is not None
        first_win.withdraw()
        first_content = app._detail_box.get("1.0", "end")
        assert "请求概览" in first_content and "服务与地址" in first_content
        print("[OK] 真实采集的结构化 detail 已在窗口中按分区渲染")
        app._show_log_detail({**rec, "seq": 2, "raw_text": "第二条日志",
                              "line": "第二条日志"})
        second_win = app._detail_win
        assert second_win is first_win, "第二次双击不应新建窗口"
        assert "#2" in second_win.title()
        content = app._detail_box.get("1.0", "end")
        assert "第二条日志" in content and "第一条日志" not in content
        print("[OK] 连续双击复用同一窗口，内容切换且标题更新（始终只有一个详情窗口）")
        app._close_detail()
        assert app._detail_win is None
        print("[OK] 关闭详情窗口后引用正确释放")
    finally:
        try:
            app._close_detail()
            root.destroy()
        except tk.TclError:
            pass


def main() -> int:
    print("=== 结构化日志详情验证 ===")
    records = test_server_details()
    test_gui(records)
    test_single_window(records)
    print("\n全部通过 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
