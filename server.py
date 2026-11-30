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
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlparse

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

#: 日志回调（GUI 可注入以接管日志输出；None 时写 stderr）
LOG_SINK: Any = None


# ---------------------------------------------------------------------------
# 请求日志
# ---------------------------------------------------------------------------


def set_log_sink(sink: Any) -> None:
    """注入日志接收器。sink(level, text) 会被逐行调用。"""
    global LOG_SINK  # noqa: PLW0603
    LOG_SINK = sink


def log(message: str) -> None:
    if LOG_SINK is not None:
        try:
            LOG_SINK("server", message)
            return
        except Exception:  # noqa: BLE001
            pass
    sys.stderr.write(f"[{SERVER_NAME}] {message}\n")
    sys.stderr.flush()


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
        endpoint = upstream.discover_endpoint(explicit_port=self.settings.upstream_port)

        # 记录调用时的模型信息（供日志展示）
        model_repr = f"{provider_id}/{model_id}" if "/" not in model_id else model_id
        if on_model:
            on_model(model_repr)

        if norm["stream"]:
            return self._stream_response(payload, provider_id, model_id, endpoint)

        result = upstream.chat(
            payload,
            provider_id=provider_id,
            timeout=self.settings.upstream_timeout,
            endpoint=endpoint,
        )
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
        first_events, rest_iter = _peek(upstream_events)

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

    # -- 通用响应 ----------------------------------------------------------

    def _send(self, status: int, headers: dict[str, str], body: bytes) -> None:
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
        length_raw = self.headers.get("Content-Length")
        length = int(length_raw) if length_raw and length_raw.isdigit() else 0
        if length <= 0:
            return {}
        if length > SETTINGS.max_body_bytes:
            raise proto.ApiError(
                f"请求体超过上限 {SETTINGS.max_body_bytes} 字节",
                http_status=413, error_type="invalid_request_error",
                code="payload_too_large",
            )
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise proto.ApiError(
                f"请求体不是合法 JSON：{exc}",
                http_status=400, error_type="invalid_request_error",
                code="invalid_json",
            ) from exc

    # -- HTTP 方法 ---------------------------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, {"Content-Length": "0"}, b"")

    def do_GET(self) -> None:  # noqa: N802
        started = time.time()
        path = urlparse(self.path).path.rstrip("/") or "/"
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
            self._send_error_obj(exc)
        except upstream.UpstreamError as exc:
            self._send_upstream_error(exc)
        except Exception as exc:  # noqa: BLE001
            self._send_internal(exc)
        finally:
            self._log_request("GET", path, started)

    def do_POST(self) -> None:  # noqa: N802
        started = time.time()
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            err = self._check_auth()
            if err:
                self._send_error_obj(err)
                return
            body = self._read_body()
            # 每个请求独立的模型标注：闭包 + 实例属性（每个连接一个 Handler 实例，线程安全）
            self._req_model = ""  # type: ignore[attr-defined]

            def _am(model_repr: str) -> None:
                # chat_completions 可能回调多次（先请求名，后真实路由名），后者覆盖前者
                self._req_model = model_repr  # type: ignore[attr-defined]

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
            self._send_error_obj(exc)
        except upstream.UpstreamError as exc:
            self._send_upstream_error(exc)
        except Exception as exc:  # noqa: BLE001
            self._send_internal(exc)
        finally:
            self._log_request("POST", path, started, getattr(self, "_req_model", ""))

    # -- 流式发送 ----------------------------------------------------------

    def _send_stream(self, headers: dict[str, str], frames: Any) -> None:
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
        try:
            for frame in frames:
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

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
            detail = f" {extra}" if extra else ""
            log(f"{method} {path}{detail} ({ms}ms)")

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        pass  # 由 _log_request 统一输出，屏蔽基类默认日志

    def handle_one_request(self) -> None:
        """抑制客户端主动断连导致的堆栈刷屏（属正常网络行为）。"""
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
    return Settings(
        host=host,
        port=port,
        api_keys=base.api_keys,
        require_auth=base.require_auth or bool(args.require_auth),
        upstream_timeout=base.upstream_timeout,
        upstream_port=base.upstream_port,
        upstream_retries=base.upstream_retries,
        max_body_bytes=base.max_body_bytes,
        max_tokens_ceiling=base.max_tokens_ceiling,
        cors_allow_origin="" if args.no_cors else base.cors_allow_origin,
        log_requests=base.log_requests,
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


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.gui:
        from server_gui import run_gui
        return run_gui(args)

    global SETTINGS  # noqa: PLW0603
    SETTINGS = build_settings(args)
    Handler.handlers = ApiHandlers(SETTINGS)

    if args.self_test:
        return self_test(SETTINGS)

    httpd = Server((SETTINGS.host, SETTINGS.port), Handler)
    print_banner(SETTINGS)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
