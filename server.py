"""MobileWork OpenAI 兼容 Web Services API。

把本机 MobileWork 客户端内置的大模型，以 **OpenAI 协议兼容** 的 HTTP API 暴露，
供任何 OpenAI SDK / 客户端 / 自有系统直接调用。

设计来源：改写自 MCP 项目 `mobilework-llm-mcp` 的模型调用实现原理，
但对外不再使用 MCP/JSON-RPC，而是标准 REST + OpenAI 协议。

支持的路由：
    GET  /health                        服务与上游健康检查
    GET  /v1/models                     模型清单（OpenAI 格式）
    GET  /v1/models/<id>                单个模型详情
    POST /v1/chat/completions           对话补全（支持 stream=true）
    POST /v1/completions                旧版文本补全（映射到 chat）
    POST /v1/embeddings                 明确返回不支持（上游无该能力）

用法：
    python server.py                       # 启动服务（默认 127.0.0.1:8788）
    python server.py --port 9000           # 指定端口
    python server.py --host 0.0.0.0        # 指定绑定地址（注意风险）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlparse

import circuit_breaker as cb
import detail_log
import mw_upstream as upstream
import openai_protocol as proto
from config import Settings
from version import __version__, full_version, version_info

#: 服务标识
SERVER_NAME = "mobilework-openai-api"
#: 版本号统一来自 version.py（单一版本来源）
SERVER_VERSION = __version__
SERVER_FULL_VERSION = full_version()

#: 全局配置（main 中覆盖）
SETTINGS = Settings()

#: MobileWork 看护实例（start_watchdog 创建，stop_watchdog 销毁）
_WATCHER: Any = None

#: 日志回调（GUI 可注入以接管日志输出；None 时写 stderr）
LOG_SINK: Any = None
#: 注入的 sink 是否支持第三个 detail 参数（旧版 sink 只有 2 个参数）
_SINK_TAKES_DETAIL: bool = False


# ---------------------------------------------------------------------------
# 请求日志
# ---------------------------------------------------------------------------


def set_log_sink(sink: Any) -> None:
    """注入日志接收器。

    兼容两种签名：
        sink(level, text)            —— 旧版（只显示文本）
        sink(level, text, detail)   —— 新版，detail 为结构化上下文字典或 None
    """
    global LOG_SINK, _SINK_TAKES_DETAIL  # noqa: PLW0603
    LOG_SINK = sink
    _SINK_TAKES_DETAIL = False
    if sink is not None:
        try:
            import inspect
            _SINK_TAKES_DETAIL = len(inspect.signature(sink).parameters) >= 3
        except (TypeError, ValueError):
            _SINK_TAKES_DETAIL = False


def log(message: str, *, detail: dict[str, Any] | None = None,
        level: str = "server") -> None:
    """输出一行日志。

    detail 是可选择的结构化上下文（请求头、请求体、响应、错误、耗时等），
    仅供 GUI 双击「日志详情」使用；命令行模式仍只输出一行文本，格式不变。
    """
    if LOG_SINK is not None:
        try:
            if _SINK_TAKES_DETAIL:
                LOG_SINK(level, message, detail)
            else:
                LOG_SINK(level, message)
            return
        except Exception:  # noqa: BLE001
            pass
    sys.stderr.write(f"[{SERVER_NAME}] {message}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# 结构化日志辅助：把 HTTP 请求/响应整理成可阅读的字段
# ---------------------------------------------------------------------------


def _clip(value: str, limit: int = 400) -> str:
    """截断过长文本，并标注原始长度（避免详情窗口被单条内容撑爆）。"""
    value = value.replace("\r", "")
    if len(value) <= limit:
        return value
    return value[:limit] + f" …（已截断，共 {len(value)} 字符）"


def _stringify(value: Any) -> str:
    """OpenAI 的 content 可能是 str / list（多模态）/ dict，统一转可读文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or item))
            else:
                parts.append(str(item))
        return " ".join(parts)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _safe_headers(headers: dict[str, str]) -> dict[str, str]:
    """请求头脱敏：Authorization / API Key / Cookie 一律打码。"""
    masked = {"authorization", "x-api-key", "cookie", "set-cookie",
              "proxy-authorization"}
    return {k: ("***（已脱敏）" if k.lower() in masked else v)
            for k, v in headers.items()}


def _summarize_request(body: Any, raw: bytes = b"") -> dict[str, Any]:
    """从请求体提取关键字段 + 消息内容预览 + 原始 JSON 片段。"""
    out: dict[str, Any] = {"bytes": len(raw)}
    if raw:
        out["raw_json"] = _clip(raw.decode("utf-8", "replace"), 3000)
    if not isinstance(body, dict):
        out["note"] = f"请求体类型为 {type(body).__name__}，非 JSON 对象"
        return out
    keys = ("model", "stream", "temperature", "top_p", "max_tokens", "n",
            "stop", "frequency_penalty", "presence_penalty", "user",
            "response_format", "seed")
    for key in keys:
        if key in body:
            out[key] = body.get(key)
    tools = body.get("tools")
    if isinstance(tools, list):
        out["tools_count"] = len(tools)
        out["tools"] = [
            (t.get("function") or {}).get("name") if isinstance(t, dict) else str(t)
            for t in tools[:10]
        ]
    msgs = body.get("messages")
    if isinstance(msgs, list):
        out["message_count"] = len(msgs)
        lines: list[dict[str, Any]] = []
        for i, m in enumerate(msgs[:10], 1):
            if isinstance(m, dict):
                lines.append({
                    "index": i,
                    "role": str(m.get("role", "")),
                    "content": _clip(_stringify(m.get("content")), 500),
                    "has_tool_calls": bool(m.get("tool_calls")),
                })
            else:
                lines.append({"index": i, "role": "?", "content": _clip(str(m), 500)})
        out["messages"] = lines
        if len(msgs) > 10:
            out["messages_omitted"] = len(msgs) - 10
    if "prompt" in body:
        out["prompt"] = _clip(_stringify(body.get("prompt")), 1000)
    out["other_keys"] = [k for k in body if k not in keys and k not in
                         ("messages", "tools", "prompt")]
    return out


def _summarize_response(body: bytes, headers: dict[str, str]) -> dict[str, Any]:
    """从响应体提取 id/model/usage/内容预览等，供详情窗口展示。"""
    out: dict[str, Any] = {"bytes": len(body)}
    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception:  # noqa: BLE001
        out["preview"] = _clip(body.decode("utf-8", "replace"), 1000)
        return out
    out["raw_json"] = _clip(body.decode("utf-8", "replace"), 3000)
    if not isinstance(obj, dict):
        return out
    out["object"] = obj.get("object")
    if "error" in obj:
        err = obj["error"]
        out["error"] = err if isinstance(err, dict) else str(err)
        return out
    for key in ("id", "model", "created", "status", "version", "server"):
        if key in obj:
            out[key] = obj.get(key)
    if isinstance(obj.get("usage"), dict):
        out["usage"] = obj["usage"]
    data = obj.get("data")
    if isinstance(data, list):
        out["data_count"] = len(data)
        out["models_preview"] = [d.get("id") for d in data[:8] if isinstance(d, dict)]
    choices = obj.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        c = choices[0]
        out["finish_reason"] = c.get("finish_reason")
        msg = c.get("message")
        if isinstance(msg, dict):
            out["content"] = _clip(_stringify(msg.get("content")), 1000)
            if msg.get("tool_calls"):
                out["tool_calls"] = msg["tool_calls"]
            if msg.get("reasoning_content"):
                out["reasoning_content"] = _clip(str(msg["reasoning_content"]), 500)
        if c.get("text") is not None:
            out["text"] = _clip(str(c["text"]), 1000)
    upstream_obj = obj.get("upstream")
    if isinstance(upstream_obj, dict):
        ep = upstream_obj.get("endpoint") or {}
        out["upstream_port"] = ep.get("port") if isinstance(ep, dict) else None
        out["upstream_ok"] = upstream_obj.get("ok")
    return out


# ---------------------------------------------------------------------------
# 路由处理核心
# ---------------------------------------------------------------------------


class ApiHandlers:
    """把 HTTP 请求映射为业务处理，返回 (status, headers, body)。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # -- 工具 --------------------------------------------------------------

    def _upstream_error(self, exc: upstream.UpstreamError) -> tuple[int, dict[str, str], bytes]:
        payload = proto.ApiError(
            str(exc),
            http_status=exc.http_status,
            error_type=exc.error_type,
            code=exc.code,
        ).to_payload()
        return exc.http_status, self._json_headers(), json.dumps(
            payload, ensure_ascii=False
        ).encode("utf-8")

    @staticmethod
    def _json_headers() -> dict[str, str]:
        return {"Content-Type": "application/json; charset=utf-8"}

    def _json(self, obj: Any, status: int = 200) -> tuple[int, dict[str, str], bytes]:
        return status, self._json_headers(), json.dumps(obj, ensure_ascii=False).encode("utf-8")

    # -- 健康检查 ----------------------------------------------------------

    def version(self) -> tuple[int, dict[str, str], bytes]:
        """版本信息：当前版本、构建日期、变更历史。"""
        return self._json(version_info())

    def ready(self) -> tuple[int, dict[str, str], bytes]:
        """轻量就绪探测：只确认服务进程在监听，不触发上游调用。

        与 /health 的区别：/health 会真实访问上游模型通道（较慢，用于诊断），
        /ready 仅用于启动探活与负载均衡探针。
        """
        return self._json({
            "status": "ready",
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "full_version": SERVER_FULL_VERSION,
        })

    def health(self) -> tuple[int, dict[str, str], bytes]:
        info = upstream.health(timeout=min(self.settings.upstream_timeout, 30.0))
        body = {
            "status": "ok" if info.get("ok") else "degraded",
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "full_version": SERVER_FULL_VERSION,
            "upstream_mode": self.settings.upstream_mode,
            "upstream_source": ("host" if self.settings.is_host_mode else "native"),
            "upstream": info,
        }
        return self._json(body, 200 if info.get("ok") else 503)

    # -- 模型清单 ----------------------------------------------------------

    def list_models(self) -> tuple[int, dict[str, str], bytes]:
        providers = upstream.load_providers()
        return self._json(proto.build_model_list(providers))

    def catalog(self) -> tuple[int, dict[str, str], bytes]:
        """模型总览：按服务商分组的完整模型清单（供服务端 GUI 展示）。"""
        providers = upstream.load_providers()
        listing = proto.build_model_list(providers)
        groups: list[dict[str, Any]] = []
        for p in providers:
            info_map = getattr(p, "info_map", {}) or {}
            items = []
            for m in p.models:
                info = info_map.get(m)
                items.append({
                    "id": m,
                    "full_id": f"{p.provider_id}/{m}",
                    "display_name": (getattr(info, "display_name", "") or m),
                    "context": getattr(info, "context", 0) or proto.CONTEXT_WINDOW,
                    "output_limit": getattr(info, "output_limit", 0),
                    "input_modalities": list(getattr(info, "input_modalities", ()) or ("text",)),
                    "reasoning": bool(getattr(info, "reasoning", False)),
                    "is_default": m == p.default_model,
                })
            groups.append({
                "provider_id": p.provider_id,
                "provider_name": p.display_name,
                "base_url": getattr(p, "base_url", ""),
                "model_count": len(items),
                "default_model": p.default_model,
                "models": items,
            })
        return self._json({
            "object": "catalog",
            "provider_count": len(groups),
            "model_count": len(listing["data"]),
            "entry_count": len(listing["data"]),
            "groups": groups,
            "entries": listing["data"],
            "config_file": str(upstream.PROVIDERS_FILE),
            "config_exists": upstream.PROVIDERS_FILE.is_file(),
        })

    def get_model(self, model_id: str) -> tuple[int, dict[str, str], bytes]:
        providers = upstream.load_providers()
        listing = proto.build_model_list(providers)["data"]
        target = unquote(model_id)
        for item in listing:
            if item["id"] == target:
                return self._json(item)
        raise proto.ApiError(
            f"模型 {target!r} 不存在", http_status=404, error_type="invalid_request_error",
            param="model", code="model_not_found",
        )

    # -- 对话补全 ----------------------------------------------------------

    def chat_completions(self, body: Any, *, on_model=None) -> tuple[int, dict[str, str], list[bytes] | bytes]:
        """处理 /v1/chat/completions。

        on_model: 可选回调，在确定模型后调用 on_model(模型描述) 供日志使用。
        """
        # 加载服务商清单，使裸模型名能反查到正确的 provider
        providers = upstream.load_providers()
        norm = proto.normalize_request(body, max_tokens_ceiling=self.settings.max_tokens_ceiling,
                                       providers=providers)
        provider_id = norm["provider"]
        model_id = norm["model"]
        payload = norm["payload"]

        # 记录调用时的模型信息（供日志展示）
        model_repr = f"{provider_id}/{model_id}" if "/" not in model_id else model_id
        if on_model:
            on_model(model_repr)

        breaker = cb.get_breaker()
        # v1.6.7 / P1：熔断检查必须在 discover_endpoint 之前。旧逻辑先探测端口
        # （4 端口 ×2s 慢探测）再检查熔断，熔断期间仍需等待探测、放大延迟。
        if not breaker.permit():
            # 熔断打开：快速失败，不压上游、不写详细日志（防风暴刷爆磁盘）。
            # 标记 ctx 以让 _log_request 跳过 detailed log。
            ctx = getattr(self, "_req_ctx", None)
            if isinstance(ctx, dict):
                ctx["circuit_open"] = True
            return self._upstream_error(breaker.quick_fail_error())

        try:
            endpoint = upstream.discover_endpoint(explicit_port=self.settings.upstream_port)
        except upstream.ClientNotRunningError as exc:
            # v1.6.7 / P1：上游不可达（client_not_running）也计入熔断，防止半死
            # 状态下所有调用方反复慢探测、大面积 503 却无熔断介入。
            breaker.report_failure(auth_failure=False, unavailable_failure=True)
            raise
        except upstream.UpstreamError as exc:
            breaker.report_failure(auth_failure=False)
            raise

        if norm["stream"]:
            return self._stream_response(payload, provider_id, model_id, endpoint)

        try:
            result = upstream.chat(
                payload,
                provider_id=provider_id,
                timeout=self.settings.upstream_timeout,
                endpoint=endpoint,
            )
        except upstream.ModelCallError as exc:
            breaker.report_failure(auth_failure=getattr(exc, "http_status", None) in (401, 403))
            raise
        except upstream.ClientNotRunningError as exc:
            # v1.6.7 / P1：连接失败/上游不可达（含半死超时映射）计入熔断
            breaker.report_failure(auth_failure=False, unavailable_failure=True)
            raise
        except upstream.UpstreamError:
            breaker.report_failure(auth_failure=False)
            raise
        breaker.report_success()
        obj = proto.build_completion_with_hint(
            result, model_id=model_id, provider_id=provider_id
        )
        # 记录上游实际路由到的模型
        routed = result.get("model")
        if routed and str(routed) != model_id:
            if on_model:
                on_model(f"{model_repr} → {routed}")
        return self._json(obj)

    def _stream_response(
        self,
        payload: dict[str, Any],
        provider_id: str,
        model_id: str,
        endpoint: upstream.Endpoint,
    ) -> tuple[int, dict[str, str], Any]:
        """构造 SSE 流：先探测首事件确认上游可用，再边拉取边产出分块。"""
        completion_id = proto.new_id("chatcmpl")
        upstream_events = upstream.stream_chat(
            payload,
            provider_id=provider_id,
            timeout=self.settings.upstream_timeout,
            endpoint=endpoint,
        )
        # 预取首事件：若上游立即失败，可在发送响应头之前抛出，从而返回正确状态码
        breaker = cb.get_breaker()
        try:
            first_events, rest_iter = _peek(upstream_events)
        except upstream.ModelCallError as exc:
            breaker.report_failure(auth_failure=getattr(exc, "http_status", None) in (401, 403))
            raise
        except upstream.ClientNotRunningError as exc:
            # v1.6.7 / P1：流式首事件预取阶段的上游不可达同样计入熔断
            breaker.report_failure(auth_failure=False, unavailable_failure=True)
            raise
        except upstream.UpstreamError:
            breaker.report_failure(auth_failure=False)
            raise
        breaker.report_success()

        def frames() -> Any:
            # 首块：role
            yield proto.sse_pack(proto.stream_chunk(
                completion_id=completion_id, model_id=model_id,
                delta={"role": "assistant", "content": ""}, provider_id=provider_id,
            ))
            finish_reason = "stop"
            usage: dict[str, Any] = {}
            for event in _chain(first_events, rest_iter):
                etype = event.get("type")
                if etype == "reasoning":
                    yield proto.sse_pack(proto.stream_chunk(
                        completion_id=completion_id, model_id=model_id,
                        delta={"reasoning_content": event.get("text", "")},
                        provider_id=provider_id,
                    ))
                elif etype == "content":
                    yield proto.sse_pack(proto.stream_chunk(
                        completion_id=completion_id, model_id=model_id,
                        delta={"content": event.get("text", "")},
                        provider_id=provider_id,
                    ))
                elif etype == "tool_calls":
                    yield proto.sse_pack(proto.stream_chunk(
                        completion_id=completion_id, model_id=model_id,
                        delta={"tool_calls": event.get("delta", [])},
                        provider_id=provider_id,
                    ))
                elif etype == "usage":
                    usage = event.get("usage") or {}
                elif etype == "done":
                    finish_reason = event.get("finish") or "stop"

            if usage:
                yield proto.sse_pack({
                    "id": completion_id, "object": "chat.completion.chunk",
                    "created": proto.now_ts(), "model": model_id,
                    "choices": [], "usage": usage,
                })
            yield proto.sse_pack(proto.stream_chunk(
                completion_id=completion_id, model_id=model_id,
                delta={}, finish_reason=finish_reason, provider_id=provider_id,
            ))
            yield proto.sse_done()

        headers = {
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
        return 200, headers, frames()

    # -- 旧版文本补全 ------------------------------------------------------

    def completions(self, body: Any, *, on_model=None) -> tuple[int, dict[str, str], bytes]:
        """把 /v1/completions 的 prompt 映射为 chat 的一条 user 消息。"""
        if not isinstance(body, dict):
            raise proto.ApiError("请求体必须是 JSON 对象")
        prompt = body.get("prompt")
        if isinstance(prompt, list):
            prompt = "\n".join(str(p) for p in prompt)
        if not isinstance(prompt, str) or not prompt:
            raise proto.ApiError("prompt 必须是非空字符串", param="prompt")

        chat_body = {
            "model": body.get("model"),
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": body.get("max_tokens"),
            "temperature": body.get("temperature"),
            "stop": body.get("stop"),
            "stream": body.get("stream", False),
        }
        status, headers, payload = self.chat_completions(chat_body, on_model=on_model)
        if status != 200 or not isinstance(payload, bytes):
            return status, headers, payload

        # 把 chat 响应转为旧版 text_completion 结构
        chat_obj = json.loads(payload.decode("utf-8"))
        choice = (chat_obj.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        legacy = {
            "id": chat_obj.get("id"),
            "object": "text_completion",
            "created": chat_obj.get("created"),
            "model": chat_obj.get("model"),
            "choices": [
                {
                    "index": 0,
                    "text": text,
                    "logprobs": None,
                    "finish_reason": choice.get("finish_reason") or "stop",
                }
            ],
            "usage": chat_obj.get("usage"),
        }
        return self._json(legacy)


# ---------------------------------------------------------------------------
# 流式辅助：先探测首个事件，判断上游是否可用
# ---------------------------------------------------------------------------


def _peek(iterator: Any) -> tuple[list[dict[str, Any]], Any]:
    """从迭代器取出首块，用于在发送 SSE 头之前发现上游错误。

    返回 (已取出的前缀事件, 剩余迭代器)。
    """
    try:
        first = next(iterator)
    except StopIteration:
        return [], iter(())
    except upstream.UpstreamError:
        raise
    return [first], iterator


def _chain(prefix: list[dict[str, Any]], rest: Any) -> Any:
    for item in prefix:
        yield item
    for item in rest:
        yield item


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = f"{SERVER_NAME}/{SERVER_VERSION}"
    protocol_version = "HTTP/1.1"

    handlers = ApiHandlers(SETTINGS)

    # -- 请求上下文（结构化日志） -------------------------------------------

    def _begin_request(self, method: str) -> dict[str, Any]:
        """每个请求建立独立上下文。

        Handler 实例虽在 keep-alive 连接上复用，但每次 do_* 都会重新调用本方法，
        因此不会把上一个请求的详情串到下一个请求上。
        """
        parsed = urlparse(self.path)
        host, port = SETTINGS.host, SETTINGS.port
        ctx: dict[str, Any] = {
            "method": method,
            "path": parsed.path,
            "query": parsed.query,
            "full_url": f"http://{host}:{port}{self.path}",
            "client": f"{self.client_address[0]}:{self.client_address[1]}",
            "start_iso": time.strftime("%Y-%m-%d %H:%M:%S"),
            "headers": _safe_headers(dict(self.headers.items())),
            "service": f"{SERVER_NAME} v{SERVER_FULL_VERSION}",
            "bind": f"{host}:{port}",
            "status": None,
            "request": None,
            "response": None,
            "error": None,
            "model_label": "",
            "stream": False,
            "request_bytes": 0,
        }
        self._req_ctx = ctx
        return ctx

    @staticmethod
    def _ctx_of(handler: "Handler") -> dict[str, Any] | None:
        ctx = getattr(handler, "_req_ctx", None)
        return ctx if isinstance(ctx, dict) else None

    def _record_error(self, exc: BaseException, with_traceback: bool = False) -> None:
        ctx = self._ctx_of(self)
        if ctx is None:
            return
        ctx["error"] = {
            "type": type(exc).__name__,
            "message": str(exc),
            "http_status": getattr(exc, "http_status", None),
            "code": getattr(exc, "code", None),
            "traceback": _clip(traceback.format_exc(), 2000) if with_traceback else "",
        }

    # -- 通用响应 ----------------------------------------------------------

    def _send(self, status: int, headers: dict[str, str], body: bytes) -> None:
        ctx = self._ctx_of(self)
        if ctx is not None:
            ctx["status"] = status
            ctx["response"] = _summarize_response(body, headers)
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        if not any(k.lower() == "content-length" for k in headers):
            self.send_header("Content-Length", str(len(body)))
        # CORS
        origin = SETTINGS.cors_allow_origin
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass  # 客户端提前断开，属预期

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, {"Content-Type": "application/json; charset=utf-8"}, body)

    def _send_error_obj(self, exc: proto.ApiError) -> None:
        self._send_json(exc.to_payload(), exc.http_status)

    # -- 鉴权 --------------------------------------------------------------

    def _check_auth(self) -> proto.ApiError | None:
        if not SETTINGS.auth_enabled:
            return None
        header = self.headers.get("Authorization", "")
        token = ""
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
        if not token:
            token = self.headers.get("X-API-Key", "").strip()
        if token and token in SETTINGS.api_keys:
            return None
        return proto.ApiError(
            "缺少或无效的 API Key。请在 Authorization: Bearer <key> 中提供。",
            http_status=401, error_type="authentication_error",
            code="invalid_api_key",
        )

    # -- 请求体读取 --------------------------------------------------------

    def _read_body(self) -> Any:
        ctx = self._ctx_of(self)
        length_raw = self.headers.get("Content-Length")
        length = int(length_raw) if length_raw and length_raw.isdigit() else 0
        if ctx is not None:
            ctx["request_bytes"] = length
        if length <= 0:
            if ctx is not None:
                ctx["request"] = {"bytes": 0, "note": "本次请求无请求体（Content-Length 为 0）"}
            return {}
        if length > SETTINGS.max_body_bytes:
            if ctx is not None:
                ctx["request"] = {"bytes": length,
                                  "note": f"请求体超过上限 {SETTINGS.max_body_bytes} 字节，未读取"}
            raise proto.ApiError(
                f"请求体超过上限 {SETTINGS.max_body_bytes} 字节",
                http_status=413, error_type="invalid_request_error",
                code="payload_too_large",
            )
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if ctx is not None:
                ctx["request"] = {
                    "bytes": len(raw),
                    "raw_json": _clip(raw.decode("utf-8", "replace"), 3000),
                    "parse_error": str(exc),
                }
            raise proto.ApiError(
                f"请求体不是合法 JSON：{exc}",
                http_status=400, error_type="invalid_request_error",
                code="invalid_json",
            ) from exc
        if ctx is not None:
            ctx["request"] = _summarize_request(obj, raw)
            ctx["stream"] = bool(obj.get("stream")) if isinstance(obj, dict) else False
        return obj

    # -- HTTP 方法 ---------------------------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, {"Content-Length": "0"}, b"")

    def do_GET(self) -> None:  # noqa: N802
        started = time.time()
        path = urlparse(self.path).path.rstrip("/") or "/"
        self._begin_request("GET")
        try:
            err = self._check_auth()
            if err:
                self._send_error_obj(err)
                return
            if path in ("/", "/health"):
                status, headers, body = self.handlers.health()
            elif path == "/ready":
                status, headers, body = self.handlers.ready()
            elif path == "/version":
                status, headers, body = self.handlers.version()
            elif path == "/v1/models":
                status, headers, body = self.handlers.list_models()
            elif path == "/v1/models/catalog":
                status, headers, body = self.handlers.catalog()
            elif path.startswith("/v1/models/"):
                status, headers, body = self.handlers.get_model(path[len("/v1/models/"):])
            else:
                self._send_json(
                    {"error": {"message": f"未知路径 {path}", "type": "invalid_request_error"}},
                    404,
                )
                return
            self._send(status, headers, body)
        except proto.ApiError as exc:
            self._record_error(exc)
            self._send_error_obj(exc)
        except upstream.UpstreamError as exc:
            self._record_error(exc)
            self._send_upstream_error(exc)
        except Exception as exc:  # noqa: BLE001
            self._record_error(exc, with_traceback=True)
            self._send_internal(exc)
        finally:
            self._log_request("GET", path, started)

    def do_POST(self) -> None:  # noqa: N802
        started = time.time()
        path = urlparse(self.path).path.rstrip("/") or "/"
        ctx = self._begin_request("POST")
        try:
            err = self._check_auth()
            if err:
                self._record_error(err)
                self._send_error_obj(err)
                return
            body = self._read_body()
            # 每个请求独立的模型标注：闭包 + 实例属性（每个连接一个 Handler 实例，线程安全）
            self._req_model = ""  # type: ignore[attr-defined]

            def _am(model_repr: str) -> None:
                # chat_completions 可能回调多次（先请求名，后真实路由名），后者覆盖前者
                self._req_model = model_repr  # type: ignore[attr-defined]
                ctx["model_label"] = model_repr

            if path == "/v1/chat/completions":
                status, headers, payload = self.handlers.chat_completions(body, on_model=_am)
            elif path == "/v1/completions":
                status, headers, payload = self.handlers.completions(body, on_model=_am)
            elif path == "/v1/embeddings":
                self._send_error_obj(proto.ApiError(
                    "上游 MobileWork 模型代理不提供 embeddings 能力。",
                    http_status=404, error_type="invalid_request_error",
                    code="not_supported",
                ))
                return
            else:
                self._send_json(
                    {"error": {"message": f"未知路径 {path}", "type": "invalid_request_error"}},
                    404,
                )
                return

            extra = getattr(self, "_req_model", "")

            if payload is not None and not isinstance(payload, bytes):
                self._send_stream(headers, payload)  # SSE 分块（迭代器）
            else:
                self._send(status, headers, payload)
        except proto.ApiError as exc:
            self._record_error(exc)
            self._send_error_obj(exc)
        except upstream.UpstreamError as exc:
            self._record_error(exc)
            self._send_upstream_error(exc)
        except Exception as exc:  # noqa: BLE001
            self._record_error(exc, with_traceback=True)
            self._send_internal(exc)
        finally:
            self._log_request("POST", path, started, getattr(self, "_req_model", ""))

    # -- 流式发送 ----------------------------------------------------------

    def _send_stream(self, headers: dict[str, str], frames: Any) -> None:
        ctx = self._ctx_of(self)
        if ctx is not None:
            ctx["status"] = 200
            ctx["stream"] = True
            ctx["response"] = {"bytes": 0, "chunks": 0,
                               "note": "SSE 流式响应（text/event-stream）"}
        self.send_response(200)
        for key, value in headers.items():
            self.send_header(key, value)
        # 流式响应不使用 Content-Length，故声明 close 让客户端读到连接结束为止
        self.send_header("Connection", "close")
        origin = SETTINGS.cors_allow_origin
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.end_headers()
        self.close_connection = True
        chunks = 0
        size = 0
        try:
            for frame in frames:
                self.wfile.write(frame)
                self.wfile.flush()
                chunks += 1
                size += len(frame)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass  # 客户端提前断开，属预期
        finally:
            if ctx is not None and isinstance(ctx.get("response"), dict):
                ctx["response"].update({"bytes": size, "chunks": chunks})

    # -- 错误 --------------------------------------------------------------

    def _send_upstream_error(self, exc: upstream.UpstreamError) -> None:
        payload = proto.ApiError(
            str(exc), http_status=exc.http_status,
            error_type=exc.error_type, code=exc.code,
        ).to_payload()
        self._send_json(payload, exc.http_status)

    def _send_internal(self, exc: Exception) -> None:
        log(f"内部错误：{type(exc).__name__}: {exc}")
        log(traceback.format_exc()[-1200:])
        self._send_json(
            {"error": {"message": f"内部错误：{type(exc).__name__}: {exc}",
                       "type": "internal_error"}},
            500,
        )

    # -- 日志 --------------------------------------------------------------

    def _log_request(self, method: str, path: str, started: float,
                     extra: str = "") -> None:
        if SETTINGS.log_requests and path != "/ready":  # /ready 为高频探活，不记录
            ms = int((time.time() - started) * 1000)
            label = f" {extra}" if extra else ""
            text = f"{method} {path}{label} ({ms}ms)"
            ctx = self._ctx_of(self)
            structured: dict[str, Any] = dict(ctx) if ctx is not None else {}
            structured.update({
                "summary": text,
                "kind": "http_request",
                "log_level": "error" if structured.get("error") else "request",
                "duration_ms": ms,
                "end_iso": time.strftime("%Y-%m-%d %H:%M:%S"),
                "model_label": extra or structured.get("model_label", ""),
                "upstream_port_file": str(getattr(upstream, "PORT_FILE", "（未提供）")),
                "auth_enabled": SETTINGS.auth_enabled,
                "cors_allow_origin": SETTINGS.cors_allow_origin,
            })
            # 大模型调用详细日志（按月分文件落盘到 logs/YYYY-MM.log），
            # 与主界面摘要行分离，不进入 GUI 日志窗口。
            # 熔断快速失败（circuit_open）不写 detailed log，仅保留主界面摘要，
            # 防止鉴权风暴期间刷爆磁盘。
            try:
                if structured.get("circuit_open"):
                    raise RuntimeError("circuit_open，跳过详细日志")
                detail_log.write_detail(structured)
            except Exception:  # noqa: BLE001
                pass
            log(text, detail=structured, level="request")

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        pass  # 由 _log_request 统一输出，屏蔽基类默认日志

    def handle_one_request(self) -> None:
        """每次请求前清空上下文，避免 keep-alive 复用实例时串扰；并抑制断连刷屏。"""
        self._req_ctx = None
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True


class Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_settings(args: argparse.Namespace) -> Settings:
    """命令行参数优先于环境变量。"""
    base = Settings()
    host = args.host or base.host
    port = args.port or base.port
    settings = Settings(
        host=host,
        port=port,
        api_keys=base.api_keys,
        require_auth=base.require_auth or bool(args.require_auth),
        upstream_timeout=base.upstream_timeout,
        upstream_port=base.upstream_port,
        upstream_mode=base.upstream_mode,
        host_port=base.host_port,
        host_admin_port=base.host_admin_port,
        host_data_dir=base.host_data_dir,
        host_exe=base.host_exe,
        mobilework_exe=base.mobilework_exe,
        upstream_retries=base.upstream_retries,
        max_body_bytes=base.max_body_bytes,
        max_tokens_ceiling=base.max_tokens_ceiling,
        detail_log_max_mb=base.detail_log_max_mb,
        detail_log_max_files=base.detail_log_max_files,
        detail_log_max_field=base.detail_log_max_field,
        circuit_breaker_enabled=base.circuit_breaker_enabled,
        circuit_breaker_threshold=base.circuit_breaker_threshold,
        circuit_breaker_cooldown=base.circuit_breaker_cooldown,
        circuit_breaker_half_open_limit=base.circuit_breaker_half_open_limit,
        cors_allow_origin="" if args.no_cors else base.cors_allow_origin,
        log_requests=base.log_requests,
    )
    apply_upstream_config(settings)
    return settings


def build_upstream_watcher(settings: Settings) -> dict[str, Any]:
    """构造看护（watchdog）参数（v1.7.0；v1.7.1 host 模式也启用看护）。

    - native 模式：watch=settings.watch_mobilework，端口取显式 upstream_port 或
      7820..7823 回退，拉起 MobileWork.exe；
    - host 模式：看护目标改为自建宿主 MWProxyHost_v0.3.2.exe（exe_path=host_exe），
      拉起时透传 `--autostart --admin-port <adm> --data-dir <dir>`（ShellExecuteW），
      候选端口限定为 host_port，深度探活走宿主控制面 POST /probe，窗口识别按
      宿主窗口标题；逻辑与 native 完全同构，切换上游来源不需要换一套看护。
    """
    if settings.is_host_mode:
        # v1.7.1：~ 展开成绝对路径再透传（MWProxyHost 的 Node 核心不会展开 ~，
        # 直接传 "~/.mobilework-host" 会被当成相对路径，数据目录就跑偏了）。
        host_dir = os.path.normpath(os.path.expanduser(settings.host_data_dir))
        return {
            "watch": bool(settings.watch_mobilework),
            "exe_path": settings.host_exe,
            "interval": settings.watch_interval,
            "cooldown": settings.watch_cooldown,
            "ports": (int(settings.host_port),),
            "restart_on_hung": settings.watch_restart_on_hung,
            "auth_check": False,
            "oidc_base": None,
            "max_restarts": settings.watch_max_restarts,
            # v1.7.1：host 目标参数（拉起透传 + 控制面探活 + 窗口标题识别）
            "target_kind": "host",
            "launch_args": (
                "--autostart",
                "--admin-port", str(int(settings.host_admin_port)),
                "--data-dir", host_dir,
            ),
            "admin_port": int(settings.host_admin_port),
            "data_dir": host_dir,
            "window_keywords": ("模型签名代理宿主", "MWProxyHost"),
        }
    ports = ((settings.upstream_port,) if getattr(settings, "upstream_port", None)
             else (7820, 7821, 7822, 7823))
    return {
        "watch": bool(settings.watch_mobilework),
        "exe_path": settings.mobilework_exe,
        "interval": settings.watch_interval,
        "cooldown": settings.watch_cooldown,
        "ports": ports,
        "restart_on_hung": settings.watch_restart_on_hung,
        "auth_check": settings.watch_auth_check,
        "oidc_base": settings.watch_oidc_base or None,
        "max_restarts": settings.watch_max_restarts,
        "target_kind": "native",
    }


def apply_upstream_config(settings: Settings) -> None:
    """把「上游来源」设置（native / host）应用到 mw_upstream 模块。

    v1.7.0：GUI 设置里选择「原生 MobileWork」或「自建 MWProxyHost_v0.3.2」后，
    由这里同步端口文件 / providers.jsonc / 候选端口 / 控制面地址。
    幂等：可在每次 build_settings / 重启服务时重复调用。
    """
    upstream.set_upstream_mode(
        settings.upstream_mode,
        host_port=settings.host_port,
        host_admin_port=settings.host_admin_port,
        host_data_dir=settings.host_data_dir,
    )


def apply_detail_log_config(settings: Settings) -> None:
    """把 Settings 中的详细日志阈值应用到 detail_log 模块（CLI/GUI 共用）。"""
    detail_log.configure(
        max_mb=settings.detail_log_max_mb,
        max_files=settings.detail_log_max_files,
        max_field=settings.detail_log_max_field,
    )


def apply_circuit_breaker_config(settings: Settings) -> None:
    """用 Settings 初始化上游 401 熔断器（CLI/GUI 启动共用）。"""
    cb.configure_breaker(
        enabled=settings.circuit_breaker_enabled,
        threshold=settings.circuit_breaker_threshold,
        cooldown=settings.circuit_breaker_cooldown,
        half_open_limit=settings.circuit_breaker_half_open_limit,
        on_open=lambda n: log(
            f"上游熔断触发：连续 {n} 次失败（401/403 登录失效或 client_not_running "
            f"代理不可达），暂停调用上游 {settings.circuit_breaker_cooldown:g}s。"),
        on_close=lambda: log("上游恢复，熔断器闭合。"),
    )


def self_test(settings: Settings) -> int:
    """自检：不进入服务循环，打印配置、上游健康与模型清单。"""
    print(f"服务：{SERVER_NAME} v{SERVER_FULL_VERSION}（构建 {version_info()['build_date']}）")
    print("配置：")
    for line in settings.describe():
        print(f"  {line}")
    print()
    print("上游健康检查：")
    info = upstream.health(timeout=min(settings.upstream_timeout, 30.0))
    print(f"  ok: {info.get('ok')}")
    if info.get("endpoint"):
        ep = info["endpoint"]
        print(f"  端口: {ep['port']}（来源：{ep['source']}）")
    if info.get("error"):
        print(f"  错误: {info['error']}")
    print(f"  路由模型: {info.get('probeRoutedModel')}")
    print()
    print("模型清单：")
    listing = proto.build_model_list(upstream.load_providers())
    for item in listing["data"]:
        print(f"  - {item['id']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mobilework-openai-api",
        description="MobileWork OpenAI 兼容 Web Services API",
    )
    parser.add_argument("--host", help="绑定地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, help="监听端口（默认 8788）")
    parser.add_argument("--self-test", action="store_true", help="自检后退出")
    parser.add_argument("--require-auth", action="store_true",
                        help="强制校验 API Key（需同时配置 MW_API_KEYS）")
    parser.add_argument("--no-cors", action="store_true", help="关闭 CORS 响应头")
    parser.add_argument("--gui", action="store_true",
                        help="以独立 Windows GUI 程序启动（显示全部日志与模型清单）")
    parser.add_argument("--logfile", help="GUI 模式下把界面日志同步写入该文件")
    return parser


def create_server(args: argparse.Namespace) -> ThreadingHTTPServer:
    """按参数构建并返回 HTTP 服务器（不启动服务循环）。"""
    global SETTINGS  # noqa: PLW0603
    SETTINGS = build_settings(args)
    apply_detail_log_config(SETTINGS)
    apply_circuit_breaker_config(SETTINGS)
    Handler.handlers = ApiHandlers(SETTINGS)
    return Server((SETTINGS.host, SETTINGS.port), Handler)


def print_banner(settings: Settings) -> None:
    log(f"{SERVER_NAME} v{SERVER_FULL_VERSION}（构建 {version_info()['build_date']}）已启动")
    for line in settings.describe():
        log(f"  {line}")
    log(f"  对话补全  : POST http://{settings.host}:{settings.port}/v1/chat/completions")
    log(f"  模型清单  : GET  http://{settings.host}:{settings.port}/v1/models")
    log(f"  模型总览  : GET  http://{settings.host}:{settings.port}/v1/models/catalog")
    log(f"  版本信息  : GET  http://{settings.host}:{settings.port}/version")
    log(f"  健康检查  : GET  http://{settings.host}:{settings.port}/health")


# ---------------------------------------------------------------------------
# MobileWork 看护（自动拉起退出/失联的客户端）
# ---------------------------------------------------------------------------


def start_watchdog(settings: Settings) -> object:
    """启动看护线程（可按配置显式关闭）。

    :returns: watcher 实例或 None（关闭/不可用时）
    """
    global _WATCHER  # noqa: PLW0603
    if _WATCHER is not None:
        return _WATCHER
    try:
        import watchdog as wd

        kw = build_upstream_watcher(settings)
        watcher = wd.MobileWorkWatcher(
            watch=kw["watch"],
            exe_path=kw["exe_path"],
            interval=kw["interval"],
            cooldown=kw["cooldown"],
            ports=kw["ports"],
            on_log=lambda level, msg: log(f"看护: {msg}", level=level),
            restart_on_hung=kw["restart_on_hung"],
            auth_check=kw["auth_check"],
            oidc_base=kw["oidc_base"],
            max_restarts=kw["max_restarts"],
            # v1.7.1：host 目标（拉起参数/控制面端口/数据目录/窗口标题）
            target_kind=kw.get("target_kind", "native"),
            launch_args=kw.get("launch_args"),
            admin_port=kw.get("admin_port"),
            data_dir=kw.get("data_dir"),
            window_keywords=kw.get("window_keywords"),
        )
        watcher.start()
        _WATCHER = watcher
        return watcher
    except Exception as exc:  # noqa: BLE001
        log(f"看护启动失败（不影响服务运行）：{type(exc).__name__}: {exc}")
        return None


def stop_watchdog() -> None:
    """停止看护线程（幂等）。"""
    global _WATCHER  # noqa: PLW0603
    watcher = _WATCHER
    _WATCHER = None
    if watcher is not None:
        try:
            watcher.stop()
            log("看护线程已停止。")
        except Exception as exc:  # noqa: BLE001
            log(f"停止看护线程异常：{type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.gui:
        from server_gui import run_gui
        return run_gui(args)

    global SETTINGS  # noqa: PLW0603
    SETTINGS = build_settings(args)
    apply_detail_log_config(SETTINGS)
    apply_circuit_breaker_config(SETTINGS)
    Handler.handlers = ApiHandlers(SETTINGS)

    if args.self_test:
        return self_test(SETTINGS)

    httpd = Server((SETTINGS.host, SETTINGS.port), Handler)
    print_banner(SETTINGS)
    start_watchdog(SETTINGS)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("已停止。")
    finally:
        stop_watchdog()
        httpd.server_close()
        detail_log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
