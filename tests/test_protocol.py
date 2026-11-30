"""OpenAI 协议层单元测试（无需网络，无需真实客户端）。

覆盖：model 拆分、messages 校验、参数边界、工具定义、多模态部件、
响应构造、空正文提示、SSE 打包、模型清单。
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import openai_protocol as proto  # noqa: E402

PASSED = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED.append(f"{name} {detail}")
        print(f"  [FAIL] {name} {detail}")


def expect_error(name: str, fn, *, param: str | None = None) -> None:
    try:
        fn()
    except proto.ApiError as exc:
        ok = param is None or exc.param == param
        check(name, ok, f"param={exc.param} msg={exc.message}")
    except Exception as exc:  # noqa: BLE001
        check(name, False, f"抛出非 ApiError：{type(exc).__name__}: {exc}")
    else:
        check(name, False, "未抛出异常")


CEIL = 262144


# ---------------------------------------------------------------------------
def test_split_model() -> None:
    print("\n== model 拆分 ==")
    check("显式 provider/model", proto.split_model("moma-x/dsv4-flash") == ("moma-x", "dsv4-flash"))
    check("裸模型名走默认 provider", proto.split_model("auto") == ("mw-auto", "auto"))
    check("空值走默认", proto.split_model(None) == ("mw-auto", "auto"))
    check("空字符串走默认", proto.split_model("  ") == ("mw-auto", "auto"))
    check("含斜杠但空段回退", proto.split_model("/x") == ("mw-auto", "/x"))
    check("多斜杠只切首个", proto.split_model("a/b/c") == ("a", "b/c"))


def test_split_model_catalog_aware() -> None:
    """回归：裸模型名必须反查到真实 provider，不能一律丢给 mw-auto。

    历史缺陷：客户端只能选 auto，其他模型都失败。
    根因一：裸模型名被丢给默认 provider mw-auto，上游返回
            400 `auto model request must use model 'auto'`。
    根因二：模型 ID 本身含斜杠（如 moma/coding-auto）被误拆成 provider=moma。
    """
    print("\n== model 拆分（清单感知）==")

    class _P:
        def __init__(self, pid, models):
            self.provider_id = pid
            self.models = tuple(models)

    providers = [
        _P("mw-auto", ["auto"]),
        _P("moma-coding-auto", ["moma/coding-auto"]),
        _P("moma-dsv4-1-flash-vip", ["dsv4.1-flash-vip"]),
        _P("moma-vip-dsv4-flash", ["moma-vip-dsv4-flash"]),
        _P("moma-dsv4-flash-hn", ["dsv4-flash-hn"]),
    ]

    # 完整 ID
    check("完整 ID 精确匹配",
          proto.split_model("moma-dsv4-flash-hn/dsv4-flash-hn", providers)
          == ("moma-dsv4-flash-hn", "dsv4-flash-hn"))
    # 裸名反查（核心修复）
    check("裸名反查到真实 provider",
          proto.split_model("dsv4-flash-hn", providers)
          == ("moma-dsv4-flash-hn", "dsv4-flash-hn"))
    check("裸名 dsv4.1-flash-vip",
          proto.split_model("dsv4.1-flash-vip", providers)
          == ("moma-dsv4-1-flash-vip", "dsv4.1-flash-vip"))
    check("裸名 moma-vip-dsv4-flash",
          proto.split_model("moma-vip-dsv4-flash", providers)
          == ("moma-vip-dsv4-flash", "moma-vip-dsv4-flash"))
    # 含斜杠的模型 ID（根因二）
    check("含斜杠模型名整体匹配",
          proto.split_model("moma/coding-auto", providers)
          == ("moma-coding-auto", "moma/coding-auto"))
    check("含斜杠模型完整 ID",
          proto.split_model("moma-coding-auto/moma/coding-auto", providers)
          == ("moma-coding-auto", "moma/coding-auto"))
    # auto 不受影响
    check("auto 仍走 mw-auto",
          proto.split_model("auto", providers) == ("mw-auto", "auto"))
    # 未知裸名：保持原有回退语义（无清单时）
    check("未知裸名回退默认 provider",
          proto.split_model("unknown-model") == ("mw-auto", "unknown-model"))
    # 无清单时保持向后兼容
    check("无清单时完整 ID 仍可切分",
          proto.split_model("moma-x/dsv4-flash") == ("moma-x", "dsv4-flash"))


def test_messages() -> None:
    print("\n== messages 校验 ==")
    ok = proto.normalize_request(
        {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        max_tokens_ceiling=CEIL,
    )
    check("基本消息归一化", ok["payload"]["messages"][0]["content"] == "hi")

    expect_error("messages 缺失", lambda: proto.normalize_request(
        {"messages": []}, max_tokens_ceiling=CEIL), param="messages")
    expect_error("messages 非数组", lambda: proto.normalize_request(
        {"messages": "x"}, max_tokens_ceiling=CEIL), param="messages")
    expect_error("role 非法", lambda: proto.normalize_request(
        {"messages": [{"role": "boss", "content": "x"}]}, max_tokens_ceiling=CEIL),
        param="messages[0].role")
    expect_error("content 为空且非 assistant", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": None}]}, max_tokens_ceiling=CEIL),
        param="messages[0].content")

    # assistant + tool_calls 允许 content 为 null
    ok2 = proto.normalize_request(
        {"messages": [{"role": "assistant", "content": None,
                       "tool_calls": [{"id": "c1", "type": "function",
                                       "function": {"name": "f", "arguments": "{}"}}]}]},
        max_tokens_ceiling=CEIL,
    )
    check("assistant+tool_calls 允许 null", ok2["payload"]["messages"][0]["content"] is None)

    expect_error("assistant 空 content 但无 tool_calls", lambda: proto.normalize_request(
        {"messages": [{"role": "assistant", "content": None}]}, max_tokens_ceiling=CEIL),
        param="messages[0].content")

    expect_error("tool 缺 tool_call_id", lambda: proto.normalize_request(
        {"messages": [{"role": "tool", "content": "r"}]}, max_tokens_ceiling=CEIL),
        param="messages[0].tool_call_id")

    ok3 = proto.normalize_request(
        {"messages": [{"role": "tool", "content": "r", "tool_call_id": "c1"}]},
        max_tokens_ceiling=CEIL,
    )
    check("tool 正常归一化", ok3["payload"]["messages"][0]["tool_call_id"] == "c1")


def test_multimodal() -> None:
    print("\n== 多模态部件 ==")
    body = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "看图"},
        {"type": "image_url", "image_url": {"url": "http://x/y.png"}},
    ]}]}
    ok = proto.normalize_request(body, max_tokens_ceiling=CEIL)
    parts = ok["payload"]["messages"][0]["content"]
    check("文本部件保留", parts[0] == {"type": "text", "text": "看图"})
    check("图片部件归一化", parts[1]["image_url"]["url"] == "http://x/y.png")

    ok2 = proto.normalize_request(
        {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": "http://a/b.png"}]}]},
        max_tokens_ceiling=CEIL,
    )
    check("image_url 字符串形式", ok2["payload"]["messages"][0]["content"][0]["image_url"]["url"] == "http://a/b.png")

    expect_error("不支持部件类型", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": [{"type": "video"}]}]},
        max_tokens_ceiling=CEIL), param="messages[0].content")
    expect_error("空部件数组", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": []}]}, max_tokens_ceiling=CEIL),
        param="messages[0].content")


def test_params() -> None:
    print("\n== 参数边界 ==")
    ok = proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}],
         "temperature": 0.7, "top_p": 0.9, "max_tokens": 4000,
         "presence_penalty": 0.5, "frequency_penalty": -0.5},
        max_tokens_ceiling=CEIL,
    )
    p = ok["payload"]
    check("temperature 透传", p["temperature"] == 0.7)
    check("top_p 透传", p["top_p"] == 0.9)
    check("max_tokens 透传", p["max_tokens"] == 4000)

    expect_error("temperature=0 拒绝", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}], "temperature": 0},
        max_tokens_ceiling=CEIL), param="temperature")
    expect_error("temperature=2 拒绝", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}], "temperature": 2},
        max_tokens_ceiling=CEIL), param="temperature")
    expect_error("temperature 非数字", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}], "temperature": "hot"},
        max_tokens_ceiling=CEIL), param="temperature")
    expect_error("max_tokens=0 拒绝", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}], "max_tokens": 0},
        max_tokens_ceiling=CEIL), param="max_tokens")
    expect_error("max_tokens 超上限拒绝", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}], "max_tokens": CEIL},
        max_tokens_ceiling=CEIL), param="max_tokens")
    expect_error("max_tokens 非整数", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}], "max_tokens": 1.5},
        max_tokens_ceiling=CEIL), param="max_tokens")
    expect_error("top_p 越界", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}], "top_p": 1.5},
        max_tokens_ceiling=CEIL), param="top_p")

    ok2 = proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}], "max_completion_tokens": 100},
        max_tokens_ceiling=CEIL,
    )
    check("max_completion_tokens 兼容", ok2["payload"]["max_tokens"] == 100)


def test_tools() -> None:
    print("\n== 工具定义 ==")
    body = {"messages": [{"role": "user", "content": "天气"}], "tools": [
        {"type": "function", "function": {"name": "get_weather", "description": "查天气",
                                          "parameters": {"type": "object", "properties": {}}}}]}
    ok = proto.normalize_request(body, max_tokens_ceiling=CEIL)
    check("工具透传", ok["payload"]["tools"][0]["function"]["name"] == "get_weather")

    ok2 = proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}],
         "tools": [{"type": "function", "function": {"name": "f"}}]},
        max_tokens_ceiling=CEIL,
    )
    check("缺省 parameters 补空 schema",
          ok2["payload"]["tools"][0]["function"]["parameters"]["type"] == "object")

    expect_error("tools 空数组", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}], "tools": []},
        max_tokens_ceiling=CEIL), param="tools")
    expect_error("function.name 缺失", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}],
         "tools": [{"type": "function", "function": {"description": "d"}}]},
        max_tokens_ceiling=CEIL), param="tools[0].function.name")
    expect_error("tool_choice 非法字符串", lambda: proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}],
         "tools": [{"type": "function", "function": {"name": "f"}}],
         "tool_choice": "sometimes"}, max_tokens_ceiling=CEIL), param="tool_choice")

    ok3 = proto.normalize_request(
        {"messages": [{"role": "user", "content": "x"}],
         "tools": [{"type": "function", "function": {"name": "f"}}],
         "tool_choice": "required"}, max_tokens_ceiling=CEIL,
    )
    check("tool_choice=required", ok3["payload"]["tool_choice"] == "required")


def test_completion_build() -> None:
    print("\n== 响应构造 ==")
    result = {"content": "你好", "reasoning": "想了一下", "tool_calls": [],
              "finish": "stop", "model": "m", "usage": {"prompt_tokens": 3,
                                                        "completion_tokens": 5, "total_tokens": 8}}
    obj = proto.build_completion(result, model_id="auto", provider_id="mw-auto")
    check("object 类型", obj["object"] == "chat.completion")
    check("正文", obj["choices"][0]["message"]["content"] == "你好")
    check("思维链保留为扩展字段",
          obj["choices"][0]["message"]["reasoning_content"] == "想了一下")
    check("usage 映射", obj["usage"]["total_tokens"] == 8)
    check("id 前缀", obj["id"].startswith("chatcmpl-"))

    # 空正文 + length → 提示
    empty = {"content": "", "reasoning": "思考", "tool_calls": [], "finish": "length",
             "model": "m", "usage": {}}
    obj2 = proto.build_completion_with_hint(empty, model_id="auto", provider_id="mw-auto")
    content2 = obj2["choices"][0]["message"]["content"]
    check("空正文给出提示", "模型未输出正文内容" in content2)
    check("提示含可操作建议", "max_tokens" in content2 and "4000" in content2)

    # 工具调用
    tc = {"content": "", "reasoning": None, "finish": "tool_calls",
          "tool_calls": [{"id": "c1", "type": "function",
                          "function": {"name": "f", "arguments": "{}"}}],
          "model": "m", "usage": {}}
    obj3 = proto.build_completion(tc, model_id="auto", provider_id="mw-auto")
    check("工具调用保留", obj3["choices"][0]["message"]["tool_calls"][0]["id"] == "c1")
    check("工具调用时 finish=tool_calls", obj3["choices"][0]["finish_reason"] == "tool_calls")


def test_sse() -> None:
    print("\n== SSE 打包 ==")
    frame = proto.sse_pack({"a": 1})
    check("SSE 前缀与结尾", frame.startswith(b"data: ") and frame.endswith(b"\n\n"))
    check("SSE 内容可解析", json.loads(frame[6:].decode().strip()) == {"a": 1})
    check("[DONE] 帧", proto.sse_done() == b"data: [DONE]\n\n")

    chunk = proto.stream_chunk(completion_id="c", model_id="m",
                               delta={"content": "x"}, provider_id="mw-auto")
    check("chunk object", chunk["object"] == "chat.completion.chunk")
    check("chunk delta", chunk["choices"][0]["delta"] == {"content": "x"})


def test_model_list() -> None:
    print("\n== 模型清单 ==")

    class P:
        def __init__(self, pid, models):
            self.provider_id = pid
            self.models = tuple(models)

    listing = proto.build_model_list([P("mw-auto", ["auto"]), P("moma-x", ["m1", "m2"])])
    ids = [i["id"] for i in listing["data"]]
    check("object=list", listing["object"] == "list")
    check("含 provider/model 形式", "moma-x/m1" in ids)
    check("含裸模型别名", "m1" in ids)
    check("无重复", len(ids) == len(set(ids)))
    check("含 context_window", listing["data"][0]["context_window"] == proto.CONTEXT_WINDOW)


def main() -> int:
    print("=" * 62)
    print("OpenAI 协议层单元测试")
    print("=" * 62)
    test_split_model()
    test_split_model_catalog_aware()
    test_messages()
    test_multimodal()
    test_params()
    test_tools()
    test_completion_build()
    test_sse()
    test_model_list()
    print("\n" + "=" * 62)
    print(f"通过 {PASSED} 项，失败 {len(FAILED)} 项")
    for f in FAILED:
        print(f"  - {f}")
    print("=" * 62)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
