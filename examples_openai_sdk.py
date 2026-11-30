"""OpenAI SDK 接入示例（需先启动服务与 MobileWork 客户端）。

本项目对外就是标准 OpenAI 协议，因此任何 OpenAI SDK 只需把 base_url
指向本服务即可，业务代码几乎不用改动。

依赖（可选，仅本示例需要）：
    pip install openai

若暂不安装 SDK，可先看本目录 README 的「标准库调用」示例。

用法：
    python examples_openai_sdk.py
"""

from __future__ import annotations

import sys

BASE_URL = "http://127.0.0.1:8788/v1"


def require_sdk():
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ImportError:
        print("未安装 openai SDK。可执行：pip install openai")
        print("或改用 README 中的标准库/curl 示例。")
        sys.exit(1)
    return OpenAI


def demo_chat(OpenAI) -> None:
    """非流式对话。"""
    client = OpenAI(base_url=BASE_URL, api_key="not-needed")
    resp = client.chat.completions.create(
        model="auto",
        messages=[{"role": "user", "content": "用一句话介绍你自己。"}],
        max_tokens=4000,
    )
    print("[非流式]")
    print("  模型:", resp.model)
    print("  回答:", resp.choices[0].message.content)
    if resp.usage:
        print("  用量:", resp.usage.total_tokens, "tokens")


def demo_stream(OpenAI) -> None:
    """流式对话。"""
    client = OpenAI(base_url=BASE_URL, api_key="not-needed")
    print("[流式]")
    print("  回答: ", end="", flush=True)
    for chunk in client.chat.completions.create(
        model="auto",
        messages=[{"role": "user", "content": "从1数到5，只输出数字。"}],
        max_tokens=4000,
        stream=True,
    ):
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if getattr(delta, "content", None):
            print(delta.content, end="", flush=True)
    print()


def demo_tools(OpenAI) -> None:
    """函数调用。"""
    client = OpenAI(base_url=BASE_URL, api_key="not-needed")
    tools = [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查询指定城市天气",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }]
    resp = client.chat.completions.create(
        model="auto",
        messages=[{"role": "user", "content": "北京天气如何？"}],
        tools=tools,
        max_tokens=4000,
    )
    msg = resp.choices[0].message
    print("[函数调用]")
    if msg.tool_calls:
        tc = msg.tool_calls[0]
        print(f"  模型请求调用 {tc.function.name}，参数 {tc.function.arguments}")

        # 回传工具结果，形成闭环
        followup = client.chat.completions.create(
            model="auto",
            messages=[
                {"role": "user", "content": "北京天气如何？"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": tc.id, "type": "function",
                     "function": {"name": tc.function.name,
                                  "arguments": tc.function.arguments}}]},
                {"role": "tool", "tool_call_id": tc.id, "content": "晴，25℃"},
            ],
            max_tokens=4000,
        )
        print("  回传工具结果后:", followup.choices[0].message.content)
    else:
        print("  模型直接回答:", msg.content)


def main() -> int:
    OpenAI = require_sdk()
    try:
        demo_chat(OpenAI)
        demo_stream(OpenAI)
        demo_tools(OpenAI)
    except Exception as exc:  # noqa: BLE001
        print(f"\n调用失败：{type(exc).__name__}: {exc}")
        print("请确认：1) 服务已启动；2) MobileWork 客户端已登录；3) base_url 端口正确。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
