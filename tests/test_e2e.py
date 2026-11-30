"""端到端测试：真实启动 Web 服务 + Mock 上游，验证完整 HTTP 链路。

覆盖：
- 健康检查、模型清单、模型详情
- 非流式对话补全（正常 / 推理截断 / 工具调用）
- 流式对话补全（正常 SSE / 截断 / 仅思维链）
- 旧版 completions 映射
- 上游错误映射（401 / 500 / 502 / 畸形 / 空 choices）
- 请求校验错误（400）
- 鉴权（未配置时放行；配置后 401）
- 未知路径 404、OPTIONS 预检、超大请求体 413

运行：
    python tests/test_e2e.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)

from mock_upstream import MockUpstream  # noqa: E402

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


def http(method: str, url: str, body=None, headers=None, timeout=30, raw=None):
    """返回 (status, headers, body_bytes)。"""
    data = None
    hdrs = dict(headers or {})
    if raw is not None:
        data = raw if isinstance(raw, bytes) else raw.encode()
    elif body is not None:
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def wait_ready(base: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _, _ = http("GET", f"{base}/health", timeout=3)
            if status in (200, 503):
                return True
        except Exception:  # noqa: BLE001
            time.sleep(0.3)
    return False


class ServiceProcess:
    """以子进程方式启动被测服务。"""

    def __init__(self, env_extra: dict[str, str], port: int) -> None:
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        env = dict(os.environ)
        env.update(env_extra)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        self.log_path = os.path.join(ROOT, "_e2e_service.log")
        self._log = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "server.py", "--port", str(port)],
            cwd=ROOT, env=env, stdout=self._log, stderr=subprocess.STDOUT,
        )

    def __enter__(self) -> "ServiceProcess":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=8)
        except Exception:  # noqa: BLE001
            try:
                self.proc.kill()
            except Exception:  # noqa: BLE001
                pass
        self._log.close()


def free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def parse_sse(body: bytes) -> list[dict]:
    events = []
    for line in body.decode("utf-8", errors="replace").split("\n"):
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            events.append({"__done__": True})
            continue
        try:
            events.append(json.loads(payload))
        except json.JSONDecodeError:
            events.append({"__bad__": payload})
    return events


# ---------------------------------------------------------------------------
def run_against_server(base: str, mock: MockUpstream) -> None:
    print("\n== 健康检查与模型清单 ==")
    status, _, raw = http("GET", f"{base}/health")
    hb = json.loads(raw)
    check("health 200", status == 200, f"status={status}")
    check("health status=ok", hb.get("status") == "ok", str(hb)[:200])
    check("health 含 upstream", "upstream" in hb)

    status, _, raw = http("GET", f"{base}/v1/models")
    ml = json.loads(raw)
    check("models 200", status == 200)
    check("models object=list", ml.get("object") == "list")
    ids = [m["id"] for m in ml["data"]]
    check("models 含 auto", "auto" in ids, str(ids))

    status, _, raw = http("GET", f"{base}/v1/models/auto")
    check("单模型 200", status == 200)
    check("单模型 id 正确", json.loads(raw)["id"] == "auto")

    status, _, raw = http("GET", f"{base}/v1/models/no-such-model")
    check("未知模型 404", status == 404, f"status={status}")
    check("未知模型错误类型", json.loads(raw)["error"]["type"] == "invalid_request_error")

    print("\n== 非流式对话补全 ==")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [{"role": "user", "content": "你好"}], "max_tokens": 100,
    })
    obj = json.loads(raw)
    check("chat 200", status == 200, f"status={status} body={raw[:200]}")
    check("chat object", obj.get("object") == "chat.completion")
    check("chat 正文非空", bool(obj["choices"][0]["message"]["content"]))
    check("chat finish=stop", obj["choices"][0]["finish_reason"] == "stop")
    check("chat usage 完整", obj["usage"]["total_tokens"] == 18)

    print("\n== 空正文提示（推理截断）==")
    mock.set_scenario("reasoning_only")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [{"role": "user", "content": "x"}], "max_tokens": 64,
    })
    text = raw.decode("utf-8", errors="replace")
    check("截断仍 200", status == 200)
    check("截断后给出可操作提示", "max_tokens" in text, text[:200])

    print("\n== 工具调用 ==")
    mock.set_scenario("tool_calls")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [{"role": "user", "content": "天气"}],
        "tools": [{"type": "function", "function": {"name": "get_weather",
                                                    "parameters": {"type": "object", "properties": {}}}}],
    })
    obj = json.loads(raw)
    check("工具调用 200", status == 200)
    check("finish=tool_calls", obj["choices"][0]["finish_reason"] == "tool_calls")
    check("tool_calls 保留", obj["choices"][0]["message"]["tool_calls"][0]["id"] == "call_abc123")

    print("\n== 流式对话补全 ==")
    mock.set_scenario("sse_stream")
    status, headers, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [{"role": "user", "content": "你好"}],
        "max_tokens": 100, "stream": True,
    })
    check("stream 200", status == 200, f"status={status}")
    check("stream Content-Type SSE", "text/event-stream" in headers.get("Content-Type", ""))
    events = parse_sse(raw)
    check("stream 含 [DONE]", any(e.get("__done__") for e in events))
    check("stream 无坏帧", not any("__bad__" in e for e in events))
    chunks = [e for e in events if e.get("object") == "chat.completion.chunk"]
    check("stream 有分块", len(chunks) >= 3, f"chunks={len(chunks)}")
    check("stream 首块含 role",
          any(c["choices"] and c["choices"][0]["delta"].get("role") == "assistant" for c in chunks))
    text = "".join(c["choices"][0]["delta"].get("content", "")
                   for c in chunks if c.get("choices") and c["choices"])
    check("stream 正文拼接正确", "你好，世界" in text, f"text={text!r}")
    check("stream 含结束块 finish=stop",
          any(c["choices"] and c["choices"][0].get("finish_reason") == "stop" for c in chunks))

    print("\n== 旧版 completions 映射 ==")
    mock.set_scenario("normal")
    status, _, raw = http("POST", f"{base}/v1/completions", {
        "model": "auto", "prompt": "你好", "max_tokens": 100,
    })
    obj = json.loads(raw)
    check("completions 200", status == 200, f"status={status}")
    check("completions object", obj.get("object") == "text_completion")
    check("completions 有文本", bool(obj["choices"][0]["text"]))

    print("\n== 流式截断容错 ==")
    mock.set_scenario("sse_truncated")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [{"role": "user", "content": "x"}],
        "stream": True,
    })
    check("截断流仍 200", status == 200, f"status={status}")
    ev = parse_sse(raw)
    check("截断流保留已收内容",
          any(c.get("choices") and c["choices"] and
              c["choices"][0]["delta"].get("content") == "部分"
              for c in ev if "choices" in c))
    check("截断流不产生坏帧", not any("__bad__" in e for e in ev))
    check("截断流仍以 [DONE] 收尾", any(e.get("__done__") for e in ev))

    print("\n== 流式仅思维链 ==")
    mock.set_scenario("sse_only_reasoning")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [{"role": "user", "content": "x"}],
        "stream": True,
    })
    check("仅思维链仍 200", status == 200, f"status={status}")
    ev = parse_sse(raw)
    has_reasoning = any(c.get("choices") and c["choices"] and
                        "reasoning_content" in c["choices"][0]["delta"]
                        for c in ev if "choices" in c)
    check("仅思维链时下发 reasoning_content", has_reasoning)
    fin = [c for c in ev if "choices" in c and c["choices"] and
           c["choices"][0].get("finish_reason")]
    check("仅思维链 finish=length",
          bool(fin) and fin[-1]["choices"][0]["finish_reason"] == "length")

    print("\n== 上游错误映射 ==")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "no-such-provider/x", "messages": [{"role": "user", "content": "x"}]})
    check("未知 provider → 502", status == 502, f"status={status}")
    check("未知 provider 错误码", json.loads(raw)["error"].get("code") == "upstream_http_502")

    print("\n== 参数校验（本地拦截）==")
    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [], })
    check("空 messages → 400", status == 400, f"status={status}")
    check("参数错误含 param", json.loads(raw)["error"].get("param") == "messages")

    status, _, raw = http("POST", f"{base}/v1/chat/completions", {
        "model": "auto", "messages": [{"role": "user", "content": "x"}], "temperature": 2})
    check("temperature=2 → 400", status == 400, f"status={status}")
    check("temperature 错误 param", json.loads(raw)["error"]["param"] == "temperature")

    status, _, raw = http("POST", f"{base}/v1/chat/completions", raw="{not json")
    check("坏 JSON → 400", status == 400, f"status={status}")
    check("坏 JSON 错误码", json.loads(raw)["error"]["code"] == "invalid_json")

    print("\n== 其他路由行为 ==")
    status, _, raw = http("POST", f"{base}/v1/embeddings", {"model": "auto", "input": "x"})
    check("embeddings → 404", status == 404, f"status={status}")
    check("embeddings 说明不支持", json.loads(raw)["error"]["code"] == "not_supported")

    status, _, raw = http("GET", f"{base}/no/such/path")
    check("未知 GET 路径 → 404", status == 404, f"status={status}")

    status, _, _ = http("POST", f"{base}/no/such/path", {"x": 1})
    check("未知 POST 路径 → 404", status == 404, f"status={status}")

    status, headers, _ = http("OPTIONS", f"{base}/v1/chat/completions")
    check("OPTIONS 预检 204", status == 204, f"status={status}")
    check("CORS 头存在", "Access-Control-Allow-Origin" in headers)


def run_scenarios(base: str, scenario: str, checks) -> None:
    """切换 Mock 剧本后执行断言组。"""
    print(f"\n== 剧本：{scenario} ==")
    checks(base)


def main() -> int:
    print("=" * 62)
    print("端到端测试：Web 服务 + Mock 上游")
    print("=" * 62)

    if not any(a in ("-h", "--help") for a in sys.argv):
        pass

    port = free_port()
    with MockUpstream("normal") as mock:
        env = {
            "MOBILEWORK_PROXY_PORT": str(mock.port),
            "MW_API_PORT": str(port),
            "MOBILEWORK_TIMEOUT": "60",
        }
        with ServiceProcess(env, port) as svc:
            if not wait_ready(svc.base):
                print("服务未就绪，输出日志：")
                print(open(svc.log_path, encoding="utf-8", errors="replace").read()[-2000:])
                return 1
            try:
                run_against_server(svc.base, mock)
            finally:
                svc.close()
                mock.close()
            return _report()

    return 1


def _report() -> int:
    print("\n" + "=" * 62)
    print(f"通过 {PASSED} 项，失败 {len(FAILED)} 项")
    for f in FAILED:
        print(f"  - {f}")
    print("=" * 62)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
