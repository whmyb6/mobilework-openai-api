"""模拟 MobileWork 上游模型代理的测试替身。

用途：不依赖真实 MobileWork 客户端，即可复现正常响应、推理模型截断、
上游错误、畸形报文、SSE 流式（正常 / 截断 / 仅思维链）等场景，
使端到端测试可重复、可断言。

剧本与真实报文结构对齐（参考原 MCP 项目 tests/mock_proxy.py）。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable

# ---------------------------------------------------------------------------
# 剧本实现
# ---------------------------------------------------------------------------


def _normal(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    payload = {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": body.get("model") or "mock-model",
        "choices": [{
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "模拟回答：收到你的消息。",
                        "reasoning": None},
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
    }
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()


def _reasoning_only(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    """推理模型 token 耗尽：只有 reasoning，content 为空，finish=length。"""
    payload = {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "model": body.get("model") or "mock-reasoner",
        "choices": [{
            "index": 0,
            "finish_reason": "length",
            "message": {"role": "assistant", "content": None,
                        "reasoning": "让我想想……（思考被截断）"},
        }],
        "usage": {"prompt_tokens": 12, "completion_tokens": 64, "total_tokens": 76},
    }
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()


def _tool_calls(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    """模型请求调用工具：finish=tool_calls，content 为空。"""
    payload = {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "model": body.get("model") or "mock-model",
        "choices": [{
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_abc123",
                    "type": "function",
                    "function": {"name": "get_weather",
                                 "arguments": "{\"city\":\"北京\"}"},
                }],
            },
        }],
        "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
    }
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()


def _empty_choices(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    payload = {"id": "x", "object": "chat.completion", "choices": [], "usage": {}}
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()


def _malformed_json(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return 200, {"Content-Type": "application/json"}, b"<html>502 Bad Gateway</html>"


def _http_500(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return 500, {"Content-Type": "application/json"}, json.dumps(
        {"error": {"code": "MW104010999", "message": "internal error"}}
    ).encode()


def _http_502_unknown_provider(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return 502, {"Content-Type": "application/json"}, json.dumps(
        {"error": "model provider 'no-such' not registered in signing proxy"}
    ).encode()


def _http_401(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return 401, {"Content-Type": "application/json"}, json.dumps(
        {"error": {"code": "MW101050006", "message": "请先登录后再使用该模型"}}
    ).encode()


def _sse_stream(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    """正常 SSE：含思维链与正文。"""
    chunks = [
        {"choices": [{"delta": {"role": "assistant", "content": ""}, "index": 0}]},
        {"choices": [{"delta": {"reasoning": "思考中…"}, "index": 0}]},
        {"choices": [{"delta": {"content": "你好"}, "index": 0}]},
        {"choices": [{"delta": {"content": "，世界"}, "index": 0}]},
        {"choices": [{"delta": {}, "index": 0, "finish_reason": "stop"}]},
    ]
    lines = ["data: " + json.dumps(c) + "\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return 200, {"Content-Type": "text/event-stream"}, "".join(lines).encode()


def _sse_truncated(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    """SSE 中途截断：无 [DONE]，且 JSON 不完整。"""
    lines = [
        "data: " + json.dumps({"choices": [{"delta": {"content": "部分"}, "index": 0}]}) + "\n\n",
        "data: {\"choices\": [{\"delta\": {\"cont",
    ]
    return 200, {"Content-Type": "text/event-stream"}, "".join(lines).encode()


def _sse_only_reasoning(body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    lines = [
        "data: " + json.dumps({"choices": [{"delta": {"reasoning": "思考" * 10}, "index": 0}]}) + "\n\n",
        "data: " + json.dumps({"choices": [{"delta": {}, "index": 0, "finish_reason": "length"}]}) + "\n\n",
        "data: [DONE]\n\n",
    ]
    return 200, {"Content-Type": "text/event-stream"}, "".join(lines).encode()


SCENARIOS: dict[str, Callable[[dict[str, Any]], tuple[int, dict[str, str], bytes]]] = {
    "normal": _normal,
    "reasoning_only": _reasoning_only,
    "tool_calls": _tool_calls,
    "empty_choices": _empty_choices,
    "malformed_json": _malformed_json,
    "http_500": _http_500,
    "http_502_unknown_provider": _http_502_unknown_provider,
    "http_401": _http_401,
    "sse_stream": _sse_stream,
    "sse_truncated": _sse_truncated,
    "sse_only_reasoning": _sse_only_reasoning,
}


# ---------------------------------------------------------------------------
# Mock Server
# ---------------------------------------------------------------------------


#: 已注册的 provider（未在列即复现「provider 未注册」的 502）
KNOWN_PROVIDERS: set[str] = {"mw-auto", "moma-x", "moma-dsv4-1-flash-vip"}


class _Handler(BaseHTTPRequestHandler):
    scenario: str = "normal"
    calls: list[dict[str, Any]] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = {}
        type(self).calls.append({
            "path": self.path, "body": body, "headers": dict(self.headers),
        })

        # provider 路由校验：未注册 provider 复现真实 502
        provider = ""
        if self.path.startswith("/p/"):
            provider = self.path[3:].split("/")[0]
        if provider and provider not in KNOWN_PROVIDERS:
            payload = json.dumps(
                {"error": f"model provider '{provider}' not registered in signing proxy"}
            ).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            return

        handler = SCENARIOS.get(type(self).scenario, _normal)
        status, headers, payload = handler(body)
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(404)  # 与真实代理一致
        self.end_headers()

    def log_message(self, *args: Any) -> None:  # noqa: A003
        pass

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True


class MockUpstream:
    """可在上下文管理器中使用的模拟上游代理。"""

    def __init__(self, scenario: str = "normal", port: int = 0) -> None:
        if scenario not in SCENARIOS:
            raise ValueError(f"未知剧本：{scenario}，可选：{sorted(SCENARIOS)}")
        _Handler.scenario = scenario
        _Handler.calls = []
        self._server = HTTPServer(("127.0.0.1", port), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def calls(self) -> list[dict[str, Any]]:
        return _Handler.calls

    def set_scenario(self, scenario: str) -> None:
        if scenario not in SCENARIOS:
            raise ValueError(f"未知剧本：{scenario}")
        _Handler.scenario = scenario

    def clear_calls(self) -> None:
        _Handler.calls = []

    def __enter__(self) -> "MockUpstream":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
