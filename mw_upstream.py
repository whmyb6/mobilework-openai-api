"""MobileWork 模型代理客户端（上游接入层）。

从原 MCP 项目 `mobilework-llm-mcp/mobilework_client.py` 迁移并增强，
保留其经实测验证的核心判断：

1. MobileWork 客户端在 127.0.0.1 上提供 OpenAI 兼容代理；
2. 端口不固定，从 %USERPROFILE%/.mobilework/model-proxy-port 动态读取；
3. 模型路由为 POST /p/<providerId>/chat/completions（无 /v1）；
4. 代理仅监听回环地址且不校验 apiKey；
5. 推理模型在 reasoning 字段消耗 token，max_tokens 需给足；
6. 判活以「能得到 HTTP 响应」为准（根路径返回 404，不能看状态码）。

仅依赖标准库，便于零依赖部署。
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from config import MOBILEWORK_HOME

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------

PORT_FILE: Path = MOBILEWORK_HOME / "model-proxy-port"
PROVIDERS_FILE: Path = MOBILEWORK_HOME / "config" / "providers.jsonc"
OFFICIAL_PROVIDERS_FILE: Path = MOBILEWORK_HOME / "official-providers.json"

#: 端口探测失败时的候选回退列表
FALLBACK_PORTS: tuple[int, ...] = (7820, 7821, 7822, 7823)

# ---------------------------------------------------------------------------
# 上游来源（v1.7.0）：原生 MobileWork 客户端 / 自建 MWProxyHost 宿主
# ---------------------------------------------------------------------------
# 原生模式（native，默认）：端口文件 ~/.mobilework/model-proxy-port，回退 7820..7823。
# 宿主编模式（host，MWProxyHost_v0.3.2）：独立登录态，默认端口 7821，端口文件
#   <host_data_dir>/model-proxy-port（默认 ~/.mobilework-host/model-proxy-port），
#   providers.jsonc 亦位于宿主数据目录；控制面 http://127.0.0.1:<admin_port>/status
#   可判断宿主是否真正就绪（running/ready/hasOfficialToken）。
# 两套状态互不影响：切换模式只改本模块的模块级路径与端口指向，不改动原客户端的
#   数据目录（~/.mobilework）也不写任何客户端文件。

UPSTREAM_MODE_NATIVE = "native"
UPSTREAM_MODE_HOST = "host"

#: 自建 MWProxyHost_v0.3.2 默认端口与数据目录
HOST_DEFAULT_PORT = 7821
HOST_DEFAULT_ADMIN_PORT = 3031
HOST_DEFAULT_DATA_DIR = "~/.mobilework-host"
HOST_NAME = "MWProxyHost"

#: 宿主控制面 /status 缓存（避免每个请求都打控制面）
_HOST_STATUS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_HOST_STATUS_TTL = 5.0

#: 默认服务商与模型（由 mw-auto 自动路由）
DEFAULT_PROVIDER = "mw-auto"
DEFAULT_MODEL = "auto"


# ---------------------------------------------------------------------------
# 异常体系
# ---------------------------------------------------------------------------


class UpstreamError(RuntimeError):
    """上游调用相关错误基类。携带可映射为 OpenAI 错误对象的信息。"""

    def __init__(
        self,
        message: str,
        *,
        http_status: int = 502,
        error_type: str = "upstream_error",
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.error_type = error_type
        self.code = code


class ClientNotRunningError(UpstreamError):
    """未检测到 MobileWork 客户端或其模型代理未启动。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, http_status=503, error_type="service_unavailable",
                         code="client_not_running")


class ModelCallError(UpstreamError):
    """上游模型请求失败（已拿到 HTTP 响应但非 2xx，或响应畸形）。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelInfo:
    """一个模型的元信息（来自 providers.jsonc）。"""

    model_id: str
    display_name: str = ""
    context: int = 0
    input_limit: int = 0
    output_limit: int = 0
    input_modalities: tuple[str, ...] = ("text",)
    reasoning: bool = False

    @property
    def name(self) -> str:
        return self.display_name or self.model_id


@dataclass(frozen=True)
class Provider:
    """一个模型服务商（对应 /p/<id>/ 路由前缀）。"""

    provider_id: str
    display_name: str
    models: tuple[str, ...]
    #: 模型的完整元信息（按 models 顺序对应）
    model_infos: tuple[ModelInfo, ...] = ()
    #: 上游 baseURL（来自配置）
    base_url: str = ""

    @property
    def default_model(self) -> str:
        return self.models[0] if self.models else DEFAULT_MODEL

    @property
    def info_map(self) -> dict[str, ModelInfo]:
        return {i.model_id: i for i in self.model_infos}


@dataclass(frozen=True)
class Endpoint:
    """探测到的上游端点。"""

    port: int
    base_url: str
    source: str  # port-file / env / fallback / explicit

    def url_for(self, provider_id: str) -> str:
        return f"{self.base_url}/p/{provider_id}/chat/completions"


# ---------------------------------------------------------------------------
# JSONC 解析（剥离注释，保留字符串内的 //）
# ---------------------------------------------------------------------------


def strip_jsonc(text: str) -> str:
    """剥离 JSONC 的 // 与 /* */ 注释。

    使用 in_str + escape 双状态，避免把字符串内的 "http://..." 误删。
    """
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue

        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue

        # 行注释
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
            continue

        # 块注释
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue

        out.append(ch)
        i += 1
    return "".join(out)


# ---------------------------------------------------------------------------
# 上游来源模式（v1.7.0）
# ---------------------------------------------------------------------------


def set_upstream_mode(
    mode: str = UPSTREAM_MODE_NATIVE,
    *,
    host_port: int = HOST_DEFAULT_PORT,
    host_admin_port: int = HOST_DEFAULT_ADMIN_PORT,
    host_data_dir: str = HOST_DEFAULT_DATA_DIR,
) -> dict[str, Any]:
    """切换上游来源并同步模块级路径/端口常量。

    幂等、线程安全（模块级赋值，GIL 原子）。切换后：
      - native：PORT_FILE/PROVIDERS_FILE/OFFICIAL_PROVIDERS_FILE 指回 ~/.mobilework，
        候选回退端口 7820..7823；
      - host：三者指向宿主数据目录（默认 ~/.mobilework-host），候选回退端口为
        host_port（默认 7821）。
    返回当前生效的指向摘要（便于日志/健康检查展示）。
    """
    global PORT_FILE, PROVIDERS_FILE, OFFICIAL_PROVIDERS_FILE, FALLBACK_PORTS  # noqa: PLW0603
    global _MODE, _HOST_PORT, _HOST_ADMIN_PORT, _HOST_DATA_DIR  # noqa: PLW0603
    normalized = (mode or UPSTREAM_MODE_NATIVE).strip().lower()
    if normalized not in (UPSTREAM_MODE_NATIVE, UPSTREAM_MODE_HOST):
        normalized = UPSTREAM_MODE_NATIVE
    _MODE = normalized
    _HOST_PORT = int(host_port or HOST_DEFAULT_PORT)
    _HOST_ADMIN_PORT = int(host_admin_port or HOST_DEFAULT_ADMIN_PORT)
    _HOST_DATA_DIR = str(host_data_dir or HOST_DEFAULT_DATA_DIR)
    _HOST_STATUS_CACHE["ts"] = 0.0
    _HOST_STATUS_CACHE["data"] = None
    if normalized == UPSTREAM_MODE_HOST:
        host_dir = Path(_HOST_DATA_DIR).expanduser()
        PORT_FILE = host_dir / "model-proxy-port"
        PROVIDERS_FILE = host_dir / "config" / "providers.jsonc"
        OFFICIAL_PROVIDERS_FILE = host_dir / "official-providers.json"
        FALLBACK_PORTS = (_HOST_PORT,)
    else:
        PORT_FILE = MOBILEWORK_HOME / "model-proxy-port"
        PROVIDERS_FILE = MOBILEWORK_HOME / "config" / "providers.jsonc"
        OFFICIAL_PROVIDERS_FILE = MOBILEWORK_HOME / "official-providers.json"
        FALLBACK_PORTS = (7820, 7821, 7822, 7823)
    return current_upstream_target()


def current_upstream_mode() -> str:
    """当前上游来源模式（native / host）。"""
    return _MODE


def current_upstream_target() -> dict[str, Any]:
    """当前上游指向摘要（模式、端口、端口文件、providers 文件、控制面地址）。"""
    return {
        "mode": _MODE,
        "label": "自建 MWProxyHost" if _MODE == UPSTREAM_MODE_HOST else "原生 MobileWork",
        "host_port": _HOST_PORT,
        "host_admin_port": _HOST_ADMIN_PORT,
        "host_data_dir": _HOST_DATA_DIR,
        "fallback_ports": list(FALLBACK_PORTS),
        "port_file": str(PORT_FILE),
        "providers_file": str(PROVIDERS_FILE),
        "admin_url": (f"http://127.0.0.1:{_HOST_ADMIN_PORT}"
                      if _MODE == UPSTREAM_MODE_HOST else ""),
    }


#: 模块级当前模式与宿主参数（set_upstream_mode 会更新）
_MODE: str = UPSTREAM_MODE_NATIVE
_HOST_PORT: int = HOST_DEFAULT_PORT
_HOST_ADMIN_PORT: int = HOST_DEFAULT_ADMIN_PORT
_HOST_DATA_DIR: str = HOST_DEFAULT_DATA_DIR


# ---------------------------------------------------------------------------
# 端口与配置发现
# ---------------------------------------------------------------------------


def _read_port_file() -> int | None:
    try:
        raw = PORT_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def host_status(*, timeout: float = 2.0, force: bool = False) -> dict[str, Any]:
    """探测自建 MWProxyHost 控制面（/status），返回宿主运行态摘要。

    仅在 host 模式有意义；native 模式返回 {"enabled": False, ...}。
    结果缓存 5 秒，避免健康检查/看护频繁打控制面。
    不抛异常：控制面不可达时返回 ok=False + error。
    """
    if _MODE != UPSTREAM_MODE_HOST:
        return {"enabled": False, "ok": False, "mode": _MODE}
    now = time.monotonic()
    if (not force and _HOST_STATUS_CACHE["data"] is not None
            and now - _HOST_STATUS_CACHE["ts"] < _HOST_STATUS_TTL):
        return _HOST_STATUS_CACHE["data"]
    info: dict[str, Any] = {
        "enabled": True,
        "ok": False,
        "admin_url": f"http://127.0.0.1:{_HOST_ADMIN_PORT}",
        "running": False,
        "ready": False,
        "port": None,
        "tokenState": None,
        "hasOfficialToken": False,
        "loginMethod": None,
        "account": None,
        "providers": [],
    }
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{_HOST_ADMIN_PORT}/status", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(data, dict):
            info.update({
                "ok": bool(data.get("ok", True)),
                "running": bool(data.get("running")),
                "ready": bool(data.get("ready")),
                "port": data.get("port"),
                "tokenState": data.get("tokenState"),
                "hasOfficialToken": bool(data.get("hasOfficialToken")),
                "loginMethod": data.get("loginMethod"),
                "account": data.get("account"),
                "providers": data.get("providers") or [],
            })
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {exc}"
    _HOST_STATUS_CACHE.update({"ts": now, "data": info})
    return info


def probe_port(port: int, timeout: float = 2.0) -> bool:
    """探测端口是否有 HTTP 服务在监听（浅层判活）。

    代理根路径对 GET 返回 404，因此以「能拿到 HTTP 响应」为存活判据，
    只要不是连接被拒即视为存活。

    注意（v1.6.7）：判活「端口能回 404」不足以证明模型通道可用。上游
    「半死」时端口仍在监听、能回 404，但 chat 请求会卡死/超时，此时所有
    业务请求都会 503。看护需改用 probe_chat 做深度判活（见 P0 修复）。
    """
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", method="GET")
    try:
        urllib.request.urlopen(req, timeout=timeout)
        return True
    except urllib.error.HTTPError:
        return True  # 有响应即存活（404 也算）
    except (urllib.error.URLError, socket.timeout, OSError):
        return False


def probe_chat(port: int, timeout: float = 8.0) -> bool:
    """深度判活：对指定端口真正发一次最小 chat 请求（v1.6.7 / P0）。

    与 probe_port（根路径 GET，404 也算活）不同，本函数走一次真实模型调用，
    能识别「端口在监听但模型通道卡死 / 会话失效」的半死状态——这正是本次
    网关大面积 503 而看护却不重启的根因。

    - 用 providers[0] 的默认模型，max_tokens 取 64（对齐 health()），content=ping；
    - 只探测传入端口（不走 discover_endpoint，避免探测期间端口漂移）；
    - 任何异常 / 超时 / HTTP 错误一律返回 False，绝不抛出（看护线程不能因探测异常退出）。
    """
    try:
        providers = load_providers()
    except Exception:  # noqa: BLE001
        return False
    probe = providers[0] if providers else None
    provider_id = probe.provider_id if probe else DEFAULT_PROVIDER
    model = probe.default_model if probe else DEFAULT_MODEL
    ep = Endpoint(port, f"http://127.0.0.1:{port}", "deep-probe")
    try:
        chat(
            {
                "model": model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 64,
            },
            provider_id=provider_id,
            timeout=timeout,
            endpoint=ep,
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def discover_endpoint(
    *,
    explicit_port: int | None = None,
    strict: bool = True,
) -> Endpoint:
    """按 4 级回退发现上游端点。

    explicit → 端口文件 → 候选扫描 → 默认。
    strict=True 时若全部失败抛 ClientNotRunningError。
    """
    if explicit_port:
        if probe_port(explicit_port) or not strict:
            return Endpoint(explicit_port, f"http://127.0.0.1:{explicit_port}", "explicit")

    file_port = _read_port_file()
    if file_port and probe_port(file_port):
        return Endpoint(file_port, f"http://127.0.0.1:{file_port}", "port-file")

    for port in FALLBACK_PORTS:
        if probe_port(port):
            return Endpoint(port, f"http://127.0.0.1:{port}", "fallback")

    if not strict:
        port = explicit_port or file_port or FALLBACK_PORTS[0]
        return Endpoint(port, f"http://127.0.0.1:{port}", "assumed")

    raise ClientNotRunningError(
        "未检测到 MobileWork 模型代理：请确认 MobileWork 客户端已启动、已登录，"
        "且至少打开过一个会话（模型通道随会话启动）。"
    )


def _parse_model_infos(raw_models: Any) -> tuple[list[str], list[ModelInfo]]:
    """解析 provider 下的 models 字段。

    兼容两种写法：
        "models": {"id": {...}}      （opencode 配置格式，实测格式）
        "models": [{"id": ...}, ...] （数组格式）
        "models": ["id", ...]        （纯字符串数组）
    """
    ids: list[str] = []
    infos: list[ModelInfo] = []

    if isinstance(raw_models, dict):
        for mid, spec in raw_models.items():
            if not isinstance(mid, str) or not mid:
                continue
            spec = spec if isinstance(spec, dict) else {}
            limit = spec.get("limit") if isinstance(spec.get("limit"), dict) else {}
            modalities = (spec.get("modalities")
                          if isinstance(spec.get("modalities"), dict) else {})
            inputs = modalities.get("input")
            if not isinstance(inputs, list) or not inputs:
                inputs = ["text"]
            ids.append(mid)
            infos.append(ModelInfo(
                model_id=mid,
                display_name=str(spec.get("name") or ""),
                context=int(limit.get("context") or 0),
                input_limit=int(limit.get("input") or 0),
                output_limit=int(limit.get("output") or 0),
                input_modalities=tuple(str(x) for x in inputs),
                reasoning=bool(spec.get("reasoning")),
            ))
        return ids, infos

    if isinstance(raw_models, list):
        for item in raw_models:
            if isinstance(item, str) and item:
                ids.append(item)
                infos.append(ModelInfo(model_id=item))
            elif isinstance(item, dict) and isinstance(item.get("id"), str):
                mid = item["id"]
                limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
                ids.append(mid)
                infos.append(ModelInfo(
                    model_id=mid,
                    display_name=str(item.get("name") or ""),
                    context=int(limit.get("context") or 0),
                    input_limit=int(limit.get("input") or 0),
                    output_limit=int(limit.get("output") or 0),
                ))
    return ids, infos


def load_providers() -> list[Provider]:
    """从 providers.jsonc 读取服务商；失败时回退内置清单。

    兼容 opencode 配置格式（顶层键为 "provider"）与旧的 "providers" 数组格式。
    """
    fallback = [
        Provider(DEFAULT_PROVIDER, "智能推荐", (DEFAULT_MODEL,),
                 (ModelInfo(DEFAULT_MODEL, "自动"),)),
    ]
    try:
        text = strip_jsonc(PROVIDERS_FILE.read_text(encoding="utf-8"))
        data = json.loads(text)
    except (OSError, json.JSONDecodeError):
        return fallback

    providers: list[Provider] = []

    # 格式一：opencode 配置 { "provider": { "<id>": {...} } }
    block = data.get("provider") if isinstance(data, dict) else None
    if isinstance(block, dict):
        for pid, spec in block.items():
            if not isinstance(pid, str) or not pid or not isinstance(spec, dict):
                continue
            options = spec.get("options") if isinstance(spec.get("options"), dict) else {}
            ids, infos = _parse_model_infos(spec.get("models") or {})
            providers.append(Provider(
                pid,
                str(spec.get("name") or pid),
                tuple(ids),
                tuple(infos),
                str(options.get("baseURL") or ""),
            ))

    # 格式二：{ "providers": [ {...}, ... ] }
    raw_list = data.get("providers") if isinstance(data, dict) else None
    if not providers and isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            pid = item.get("id") or item.get("providerId") or item.get("name")
            if not isinstance(pid, str) or not pid:
                continue
            options = item.get("options") if isinstance(item.get("options"), dict) else {}
            ids, infos = _parse_model_infos(item.get("models") or [])
            providers.append(Provider(
                pid,
                str(item.get("name") or item.get("displayName") or pid),
                tuple(ids),
                tuple(infos),
                str(options.get("baseURL") or ""),
            ))

    # 保证 mw-auto 始终在列且排首位
    if not any(p.provider_id == DEFAULT_PROVIDER for p in providers):
        providers.insert(0, Provider(DEFAULT_PROVIDER, "智能推荐", (DEFAULT_MODEL,),
                                     (ModelInfo(DEFAULT_MODEL, "自动"),)))
    return providers or fallback


def load_official_provider_ids() -> list[str]:
    """读取官方可用服务商 id 清单。"""
    try:
        data = json.loads(OFFICIAL_PROVIDERS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, str)]
    if isinstance(data, dict):
        ids = data.get("providers") or data.get("ids") or []
        if isinstance(ids, list):
            return [x for x in ids if isinstance(x, str)]
    return []


def resolve_provider_model(
    providers: list[Provider],
    provider_id: str | None,
    model: str | None,
) -> tuple[str, str]:
    """解析 provider / model，缺省时回退到 mw-auto + 该 provider 默认模型。"""
    if not provider_id:
        provider_id = DEFAULT_PROVIDER
    target = next((p for p in providers if p.provider_id == provider_id), None)
    if target is None and provider_id != DEFAULT_PROVIDER:
        # 未在清单中：仍透传，交给上游判定（可能是自定义 provider）
        return provider_id, model or DEFAULT_MODEL
    if target is None:
        return DEFAULT_PROVIDER, model or DEFAULT_MODEL
    return provider_id, model or target.default_model


# ---------------------------------------------------------------------------
# 请求构造与 HTTP 调用
# ---------------------------------------------------------------------------


def _build_request(url: str, payload: dict[str, Any], timeout: float) -> urllib.request.Request:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json, text/event-stream",
            # 代理不校验该值，保留以兼容（占位）
            "Authorization": "Bearer mobilework-local",
            "User-Agent": "mobilework-openai-api/1.0",
        },
    )


def _http_error_to_upstream(exc: urllib.error.HTTPError) -> ModelCallError:
    """把上游 HTTP 错误映射为带语义的异常。"""
    detail = ""
    try:
        raw = exc.read().decode("utf-8", errors="replace")
        obj = json.loads(raw)
        if isinstance(obj, dict):
            err = obj.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("code") or "")
            elif isinstance(err, str):
                detail = err
            if not detail and obj.get("message"):
                detail = str(obj["message"])
    except Exception:  # noqa: BLE001
        detail = ""

    code = f"upstream_http_{exc.code}"
    message = detail or exc.reason or "上游返回错误"
    # 401/403 语义：登录态失效
    if exc.code in (401, 403):
        return ModelCallError(
            f"上游鉴权失败（{exc.code}）：{message}。"
            "请在 MobileWork 客户端重新登录后重试。",
            http_status=401, error_type="authentication_error", code=code,
        )
    if exc.code == 404:
        return ModelCallError(
            f"上游路径不存在（404）：{message}。请确认 provider/model 是否正确。",
            http_status=404, error_type="invalid_request_error", code=code,
        )
    if exc.code == 429:
        return ModelCallError(
            f"上游限流（429）：{message}", http_status=429,
            error_type="rate_limit_error", code=code,
        )
    return ModelCallError(
        f"上游错误（{exc.code}）：{message}",
        http_status=502, error_type="upstream_error", code=code,
    )


def chat(
    payload: dict[str, Any],
    *,
    provider_id: str,
    timeout: float,
    endpoint: Endpoint | None = None,
) -> dict[str, Any]:
    """非流式调用上游，返回归一化后的结果字典。

    返回：{"content","reasoning","tool_calls","finish","model","usage","raw"}
    """
    ep = endpoint or discover_endpoint()
    url = ep.url_for(provider_id)
    req = _build_request(url, payload, timeout)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise _http_error_to_upstream(exc) from exc
    except (urllib.error.URLError, socket.timeout, OSError) as exc:
        raise ClientNotRunningError(f"无法连接上游模型代理：{exc}") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ModelCallError(
            f"上游返回非 JSON 内容（可能代理异常）：{raw[:200]!r}",
            error_type="upstream_error", code="malformed_response",
        ) from exc

    if not isinstance(data, dict):
        raise ModelCallError("上游响应不是 JSON 对象", code="malformed_response")

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ModelCallError(
            "上游响应缺少 choices（模型未返回结果）", code="empty_choices"
        )

    choice0 = choices[0] if isinstance(choices[0], dict) else {}
    message = choice0.get("message") if isinstance(choice0.get("message"), dict) else {}
    content = message.get("content")
    reasoning = message.get("reasoning")
    tool_calls = message.get("tool_calls")

    return {
        "content": content if isinstance(content, str) else ("" if content is None else str(content)),
        "reasoning": reasoning if isinstance(reasoning, str) else None,
        "tool_calls": tool_calls if isinstance(tool_calls, list) else [],
        "finish": choice0.get("finish_reason") or "stop",
        "model": data.get("model") or payload.get("model") or "",
        "usage": data.get("usage") if isinstance(data.get("usage"), dict) else {},
        "raw": data,
    }


def stream_chat(
    payload: dict[str, Any],
    *,
    provider_id: str,
    timeout: float,
    endpoint: Endpoint | None = None,
) -> Iterator[dict[str, Any]]:
    """流式调用上游，逐块产出增量事件。

    产出事件类型：
        {"type":"role","role":"assistant"}
        {"type":"reasoning","text":...}
        {"type":"content","text":...}
        {"type":"tool_calls","delta":[...]}
        {"type":"usage","usage":{...}}
        {"type":"done","finish":...}
    """
    ep = endpoint or discover_endpoint()
    url = ep.url_for(provider_id)
    req = _build_request(url, {**payload, "stream": True}, timeout)

    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise _http_error_to_upstream(exc) from exc
    except (urllib.error.URLError, socket.timeout, OSError) as exc:
        raise ClientNotRunningError(f"无法连接上游模型代理：{exc}") from exc

    finish_reason: str | None = None
    try:
        for raw_line in resp:
            if not raw_line:
                continue
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data_str = line[len("data:"):].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue  # 截断或半截 JSON，跳过
            if not isinstance(chunk, dict):
                continue
            if isinstance(chunk.get("usage"), dict):
                yield {"type": "usage", "usage": chunk["usage"]}
            for choice in chunk.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                if delta.get("role"):
                    yield {"type": "role", "role": delta["role"]}
                if delta.get("reasoning"):
                    yield {"type": "reasoning", "text": delta["reasoning"]}
                if delta.get("content"):
                    yield {"type": "content", "text": delta["content"]}
                if delta.get("tool_calls"):
                    yield {"type": "tool_calls", "delta": delta["tool_calls"]}
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
    finally:
        resp.close()

    yield {"type": "done", "finish": finish_reason or "stop"}


def health(*, timeout: float = 30.0) -> dict[str, Any]:
    """健康检查：探测端口并发一次最小请求验证模型通道。

    v1.7.0：返回体增加 upstream_mode（native/host）与 host（自建宿主状态，
    仅 host 模式有意义），便于 /health 与 GUI 区分当前上游来源。
    """
    info: dict[str, Any] = {
        "ok": False, "endpoint": None, "providers": [],
        "mode": current_upstream_mode(),
        "mode_label": ("自建 MWProxyHost" if current_upstream_mode() == UPSTREAM_MODE_HOST
                       else "原生 MobileWork"),
    }
    if current_upstream_mode() == UPSTREAM_MODE_HOST:
        info["host"] = host_status(timeout=min(timeout, 3.0))
    try:
        ep = discover_endpoint()
    except ClientNotRunningError as exc:
        info["error"] = str(exc)
        return info

    info["endpoint"] = {"port": ep.port, "baseUrl": ep.base_url, "source": ep.source}
    providers = load_providers()
    info["providers"] = [
        {"providerId": p.provider_id, "name": p.display_name, "models": list(p.models)}
        for p in providers
    ]

    probe = providers[0] if providers else None
    if probe:
        try:
            res = chat(
                {
                    "model": probe.default_model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 64,
                },
                provider_id=probe.provider_id,
                timeout=timeout,
                endpoint=ep,
            )
            info["ok"] = True
            info["probeProvider"] = probe.provider_id
            info["probeRoutedModel"] = res.get("model")
        except UpstreamError as exc:
            info["error"] = str(exc)
    return info
