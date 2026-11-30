"""真实环境验证：对已启动的本服务发起真实模型调用。

验证项：
1. GET /health 上游真实可用
2. GET /v1/models 模型清单
3. POST /v1/chat/completions 非流式（真模型回答）
4. POST /v1/chat/completions 流式（SSE 增量与 [DONE]）
5. 函数调用
6. 参数校验（本地拦截）

用法：
    python tests/verify_live.py [--base http://127.0.0.1:8899]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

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


def http(method, url, body=None, headers=None, timeout=180):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def stream_call(base: str, body: dict, timeout: float = 180) -> tuple[int, list[dict], bool]:
    """发起流式请求，逐行读取 SSE。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/v1/chat/completions", data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    events: list[dict] = []
    done = False
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = resp.status
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
                break
            try:
                events.append(json.loads(payload))
            except json.JSONDecodeError:
                pass
    return status, events, done


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8899")
    args = parser.parse_args()
    base = args.base.rstrip("/")

    print("=" * 62)
    print(f"真实环境验证：{base}")
    print("=" * 62)

    print("\n== 1. 健康检查 ==")
    status, _, raw = http("GET", f"{base}/health")
    hb = json.loads(raw)
    check("health 200", status == 200, f"status={status}")
    check("上游真实可用", hb.get("upstream", {}).get("ok") is True)
    ep = hb.get("upstream", {}).get("endpoint") or {}
    check("探测到上游端口", bool(ep.get("port")), str(ep))
    print(f"    上游端口={ep.get('port')} 来源={ep.get('source')} "
          f"路由模型={hb.get('upstream', {}).get('probeRoutedModel')}")

    print("\n== 2. 模型清单 ==")
    status, _, raw = http("GET", f"{base}/v1/models")
    ml = json.loads(raw)
    check("models 200", status == 200)
    check("object=list", ml.get("object") == "list")
    ids = [m["id"] for m in ml["data"]]
    check("清单非空", bool(ids), str(ids))
    print(f"    模型：{ids}")

    print("\n== 3. 非流式对话（真实模型）==")
    q = "请用一句话说明什么是大语言模型的上下文窗口。"
    t0 = time.time()
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto",
        "messages": [{"role": "user", "content": q}],
        "max_tokens": 4000,
    })
    elapsed = time.time() - t0
    obj = json.loads(raw)
    check("chat 200", status == 200, f"status={status} body={raw[:200]}")
    check("object=chat.completion", obj.get("object") == "chat.completion")
    content = obj["choices"][0]["message"]["content"]
    check("正文非空", bool(content and content.strip()), repr(content)[:120])
    check("finish=stop", obj["choices"][0]["finish_reason"] == "stop")
    check("usage 有 token 统计", (obj.get("usage") or {}).get("total_tokens", 0) > 0)
    check("model 字段回填", bool(obj.get("model")))
    print(f"    耗时 {elapsed:.1f}s，回答：{content[:80]}...")

    print("\n== 4. 流式对话（真实模型）==")
    status, events, done = stream_call(base, {
        "model": "auto",
        "messages": [{"role": "user", "content": "从1数到5，只输出数字。"}],
        "max_tokens": 4000,
        "stream": True,
    })
    check("stream 200", status == 200, f"status={status}")
    check("收到 [DONE]", done)
    chunks = [e for e in events if e.get("object") == "chat.completion.chunk"]
    check("chunk 数量 > 1", len(chunks) > 1, f"n={len(chunks)}")
    text = "".join(
        c["choices"][0]["delta"].get("content", "")
        for c in chunks if c.get("choices")
    )
    check("流式正文可拼接", bool(text.strip()), repr(text)[:120])
    check("含结束块", any(c.get("choices") and c["choices"][0].get("finish_reason")
                         for c in chunks))
    has_role = any(c.get("choices") and c["choices"][0]["delta"].get("role") for c in chunks)
    check("首块含 role", has_role)
    print(f"    chunk 数 {len(chunks)}，拼接正文：{text[:80]!r}")

    print("\n== 5. 函数调用 ==")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto",
        "messages": [{"role": "user", "content": "北京现在天气怎么样？"}],
        "tools": [{
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "查询指定城市的天气",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string", "description": "城市名"}},
                    "required": ["city"],
                },
            },
        }],
        "tool_choice": "auto",
        "max_tokens": 4000,
    })
    obj = json.loads(raw)
    check("函数调用请求 200", status == 200, f"status={status}")
    msg = obj["choices"][0]["message"]
    tc = msg.get("tool_calls") or []
    if tc:
        check("模型请求调用工具", tc[0]["function"]["name"] == "get_weather", str(tc)[:160])
        check("arguments 为字符串", isinstance(tc[0]["function"]["arguments"], str))
        print(f"    工具调用：{tc[0]['function']['name']} {tc[0]['function']['arguments'][:80]}")
    else:
        # 模型可能直接回答而非调用工具，这不属于服务缺陷
        check("模型未调用工具时给出正文", bool(msg.get("content")),
              str(msg)[:160])
        print(f"    模型选择直接回答：{str(msg.get('content'))[:80]}")

    print("\n== 6. 参数校验（本地拦截，不消耗算力）==")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [{"role": "user", "content": "x"}], "temperature": 2})
    check("temperature=2 → 400", status == 400, f"status={status}")

    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [], })
    check("空 messages → 400", status == 400, f"status={status}")

    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [{"role": "user", "content": "x"}],
        "max_tokens": 999999999})
    check("max_tokens 超限 → 400", status == 400, f"status={status}")

    print("\n== 7. 取消算力消耗的失败场景 ==")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "no-such-provider-xyz/foo",
        "messages": [{"role": "user", "content": "x"}]})
    check("未知 provider → 502", status == 502, f"status={status}")

    print("\n" + "=" * 62)
    print(f"通过 {PASSED} 项，失败 {len(FAILED)} 项")
    for f in FAILED:
        print(f"  - {f}")
    print("=" * 62)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
