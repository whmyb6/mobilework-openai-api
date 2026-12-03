"""对话日志行（主界面显示与大模型对话信息）回归测试。

覆盖：
1. _extract_ask 从 context 提取最后一条 user 消息；
2. _extract_reply 优先用流式累计正文，其次用响应内容；
3. _log_conversation 在 chat 级别输出「提问/回复」两行；
4. 非对话路径（/v1/models）不输出对话行；
5. log_requests=False 时不输出对话行。

纯标准库，直接运行：python test_conversation_log.py
"""

from __future__ import annotations

import io
import sys
import types

import server as srv


def _collect_logs() -> tuple[list[tuple[str, str]], object]:
    logs: list[tuple[str, str]] = []

    def sink(level: str, text: str, detail=None) -> None:  # noqa: ANN001
        logs.append((level, text))

    srv.set_log_sink(sink)
    return logs, sink


def _make_handler(resp_parts: list[str]):
    """构造一个最小 Handler 替身，仅用于调用 _log_conversation。"""
    h = types.SimpleNamespace()
    h._resp_text_parts = resp_parts
    return h


def test_extract_ask_last_user() -> None:
    ctx = {"request": {"messages": [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "第一个问题"},
        {"role": "assistant", "content": "回答"},
        {"role": "user", "content": "最后的问题"},
    ]}}
    assert srv._extract_ask(ctx) == "最后的问题", srv._extract_ask(ctx)
    print("[PASS] _extract_ask 取最后一条 user 消息")


def test_extract_ask_prompt_fallback() -> None:
    ctx = {"request": {"prompt": "补全文本"}}
    assert srv._extract_ask(ctx) == "补全文本"
    print("[PASS] _extract_ask 无 messages 时回退 prompt")


def test_extract_reply_stream_priority() -> None:
    ctx = {"response": {"content": "响应里的内容"}}
    assert srv._extract_reply(ctx, "流式累计正文") == "流式累计正文"
    assert srv._extract_reply(ctx, "") == "响应里的内容"
    print("[PASS] _extract_reply 流式正文优先、回退响应内容")


def test_log_conversation_outputs_two_lines() -> None:
    logs, _ = _collect_logs()
    ctx = {"request": {"messages": [{"role": "user", "content": "只回复两个字：正常"}]},
           "response": {"content": "正常"}}
    h = _make_handler(["正常"])
    srv.Handler._log_conversation(h, "/v1/chat/completions", ctx)
    chat_lines = [t for lv, t in logs if lv == "chat"]
    assert any("提问: 只回复两个字：正常" in t for t in chat_lines), chat_lines
    assert any("回复: 正常" in t for t in chat_lines), chat_lines
    print("[PASS] _log_conversation 输出提问/回复两行")


def test_log_conversation_skips_non_chat_path() -> None:
    logs, _ = _collect_logs()
    ctx = {"request": {"messages": [{"role": "user", "content": "x"}]},
           "response": {"content": "y"}}
    h = _make_handler(["y"])
    srv.Handler._log_conversation(h, "/v1/models", ctx)
    assert not [t for lv, t in logs if lv == "chat"], logs
    print("[PASS] 非对话路径不输出对话行")


def test_log_conversation_respects_log_requests_off() -> None:
    logs, _ = _collect_logs()
    old = srv.SETTINGS
    try:
        srv.SETTINGS = srv.Settings(log_requests=False) if hasattr(
            srv.Settings, "__dataclass_fields__") else old
        if srv.SETTINGS is old:
            print("[SKIP] SETTINGS 非 dataclass，跳过")
            return
        ctx = {"request": {"messages": [{"role": "user", "content": "x"}]},
               "response": {"content": "y"}}
        h = _make_handler(["y"])
        srv.Handler._log_conversation(h, "/v1/chat/completions", ctx)
        assert not [t for lv, t in logs if lv == "chat"], logs
        print("[PASS] log_requests=False 时不输出对话行")
    finally:
        srv.SETTINGS = old


def main() -> int:
    test_extract_ask_last_user()
    test_extract_ask_prompt_fallback()
    test_extract_reply_stream_priority()
    test_log_conversation_outputs_two_lines()
    test_log_conversation_skips_non_chat_path()
    test_log_conversation_respects_log_requests_off()
    print("\n全部对话日志测试通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
