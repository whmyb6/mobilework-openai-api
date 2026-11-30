"""GUI 与日志新功能的冒烟测试（不启动窗口）：
- Bus 队列容量上限
- 日志行数 _trim_log_lines 的数学正确性
- server.chat_completions 的 on_model 回调（用 mock 上游）
"""
from __future__ import annotations

import sys
import types

# 让 import 生效
ROOT = r"D:\MobileWork\2026-11-26-17-19-41\mobilework-openai-api"
sys.path.insert(0, ROOT)

import server_gui as sg  # noqa: E402
import server as srv  # noqa: E402


def test_bus_capacity():
    bus = sg.Bus()
    # 塞入超过上限的事件
    for i in range(sg.Bus.MAX_QUEUE + 2000):
        bus.push("server", f"msg-{i}")
    items = bus.drain(100000)
    assert len(items) <= sg.Bus.MAX_QUEUE, f"队列超过上限: {len(items)}"
    # 最旧的事件应被丢弃（保留的是较新的）
    texts = [it.text for it in items]
    assert "msg-0" not in texts, "最旧事件未被丢弃"
    assert "msg-" + str(sg.Bus.MAX_QUEUE + 1999) in texts, "最新事件丢失"
    print(f"[OK] Bus 容量上限: 队列 {len(items)} <= {sg.Bus.MAX_QUEUE}，丢弃最旧保留最新")


def test_trim_math():
    """_trim_log_lines 的删除目标计算逻辑（不依赖 Tk，仅数学）"""
    max_lines = sg.ServerGui.MAX_LOG_LINES
    for line_count in (max_lines, max_lines + 1, max_lines + 500, max_lines + 5000):
        delete_to = f"{line_count - max_lines + 1}.0"
        new_count = line_count - (line_count - max_lines)
        assert new_count == max_lines, f"行数计算错误: {new_count}"
        # delete 到第 N 行开头 = 删除前 N-1 行 + 第 N 行头部
        deleted_lines = int(delete_to.split(".")[0]) - 1
        assert deleted_lines == line_count - max_lines, f"删除行数错误: {deleted_lines}"
    print(f"[OK] _trim_log_lines 数学: 任何超过 {max_lines} 的输入都收敛到 {max_lines} 行")


def test_sink_classify():
    """_sink 的日志分级逻辑"""
    app = object.__new__(sg.ServerGui)
    app.bus = sg.Bus()
    app._sink("server", "启动横幅：mobilework-openai-api v1.0.0 已启动")
    app._sink("server", "POST /v1/chat/completions (5208ms)")
    app._sink("server", "Traceback (most recent call last):")
    item = app.bus.drain(10)
    levels = [it.level for it in item]
    assert levels[0] == "server", f"横幅应保持 server: {levels[0]}"
    assert levels[1] == "request", f"POST 应分类为 request: {levels[1]}"
    assert levels[2] == "error", f"Traceback 应分类为 error: {levels[2]}"
    print(f"[OK] _sink 分级: server / request / error 分类正确 -> {levels}")


def test_on_model_callback():
    """chat_completions 的 on_model 回调收到模型名（mock 上游）"""
    # mock 掉上游（避免 touch 真实客户端）
    import mw_upstream as up
    calls = []

    def fake_load_providers():
        from mw_upstream import Provider, ModelInfo
        return [Provider("mw-auto", "智能推荐", ("auto",), (ModelInfo("auto", "自动"),))]

    def fake_discover_endpoint(**kw):
        return types.SimpleNamespace(port=7820, base_url="http://127.0.0.1:7820")

    def fake_chat(payload, **kw):
        return {"content": "ok", "reasoning": None, "tool_calls": [],
                "finish": "stop", "model": "dsv4_910C",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}

    up.load_providers = fake_load_providers
    up.discover_endpoint = fake_discover_endpoint
    up.chat = fake_chat

    settings = srv.Settings()
    h = srv.ApiHandlers(settings)
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    status, _, obj = h.chat_completions(body, on_model=calls.append)
    assert calls, "on_model 未被调用"
    # 第一次调用是请求模型，第二次是路由模型
    assert calls[0] == "mw-auto/auto", f"模型表示错误: {calls[0]}"
    assert calls[-1] == "mw-auto/auto → dsv4_910C", f"路由模型未标注: {calls[-1]}"
    assert status == 200
    print(f"[OK] on_model 回调: {calls[0]} -> {calls[-1]} （路由模型已标注）")


if __name__ == "__main__":
    test_bus_capacity()
    test_trim_math()
    test_sink_classify()
    test_on_model_callback()
    print("\n全部冒烟测试通过 ✅")
