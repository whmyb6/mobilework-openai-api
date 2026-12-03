"""OpenAI 协议映射层。

职责：
1. 校验并归一化 OpenAI 兼容请求（/v1/chat/completions 等）；
2. 把归一化请求翻译成 MobileWork 上游可接受的载荷；
3. 把上游结果封装成标准 OpenAI 响应体（含流式分块）；
4. 统一 OpenAI 风格的错误对象。

与上游的映射要点：
- 上游路由为 /p/<providerId>/chat/completions，因此 model 字段需拆为
  provider 与 model 两部分：支持 "provider/model" 与纯 "model" 两种写法；
- temperature 为开区间 (0,2)、max_tokens ∈ [1, 262144)，越界在本地拦截；
- 推理模型的思维链字段 reasoning 不透传到标准 OpenAI 响应体，
  而是以扩展字段 reasoning_content 提供（便于兼容客户端读取）。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from mw_upstream import DEFAULT_MODEL, DEFAULT_PROVIDER

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 允许的消息角色
VALID_ROLES = ("system", "user", "assistant", "tool", "developer")

#: temperature 开区间（与上游实测一致）
TEMP_EXCLUSIVE_MIN = 0.0
TEMP_EXCLUSIVE_MAX = 2.0

#: max_tokens 下界（上界由配置提供）
MAX_TOKENS_MIN = 1

#: 文档声明的上下文窗口（供 /v1/models 展示）
CONTEXT_WINDOW = 389120

#: 支持的多模态部件类型
VALID_PART_TYPES = ("text", "image_url")


# ---------------------------------------------------------------------------
# 错误对象（OpenAI 格式）
# ---------------------------------------------------------------------------


class ApiError(Exception):
    """可映射为 OpenAI 错误响应的异常。"""

    def __init__(
        self,
        message: str,
        *,
        http_status: int = 400,
        error_type: str = "invalid_request_error",
        param: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.http_status = http_status
        self.error_type = error_type
        self.param = param
        self.code = code

    def to_payload(self) -> dict[str, Any]:
        err: dict[str, Any] = {
            "message": self.message,
            "type": self.error_type,
        }
        if self.param is not None:
            err["param"] = self.param
        if self.code is not None:
            err["code"] = self.code
        return {"error": err}


# ---------------------------------------------------------------------------
# 基础构造工具
# ---------------------------------------------------------------------------


def new_id(prefix: str = "chatcmpl") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:24]}"


def now_ts() -> int:
    return int(time.time())


def split_model(model: str | None, providers: Any = None) -> tuple[str, str]:
    """把请求中的 model 解析为 (provider_id, model_id)。

    支持四种写法：
        "moma-dsv4-1-flash-vip/dsv4.1-flash-vip"  → 完整 ID，精确匹配
        "dsv4.1-flash-vip"                        → 裸模型名，经清单反查所属 provider
        "moma/coding-auto"                        → 模型 ID 本身含斜杠，经清单精确匹配
        None / ""                                 → 完全默认

    重要：裸模型名不能一律丢给默认 provider `mw-auto`——上游的 mw-auto 路由
    只接受 model="auto"，其他值会返回 400 `auto model request must use model 'auto'`。
    因此当 providers 可用时，一律先经清单反查真实 provider。

    传入 providers=None 时退化为纯字符串切分（保持向后兼容）。
    """
    if not model or not isinstance(model, str):
        return DEFAULT_PROVIDER, DEFAULT_MODEL
    text = model.strip()
    if not text:
        return DEFAULT_PROVIDER, DEFAULT_MODEL

    # --- 清单感知解析（首选路径）----------------------------------------
    if providers:
        # 1) 完整 ID 精确匹配：f"{provider_id}/{model_id}"
        for p in providers:
            pid = getattr(p, "provider_id", "")
            for m in (getattr(p, "models", ()) or ()):
                if text == f"{pid}/{m}":
                    return pid, m
        # 2) 裸模型名匹配（注意：模型 ID 本身可能含斜杠，必须整体比较）
        for p in providers:
            pid = getattr(p, "provider_id", "")
            for m in (getattr(p, "models", ()) or ()):
                if text == m:
                    return pid, m
        # 3) provider 前缀 + 模型名较短写法（如 "moma-dsv4-flash-hn/dsv4-flash-hn" 已覆盖）
        #    若前缀是已注册 provider，则透传，由上游判定
        if "/" in text:
            provider, _, rest = text.partition("/")
            provider, rest = provider.strip(), rest.strip()
            if provider and rest and any(
                getattr(p, "provider_id", "") == provider for p in providers
            ):
                return provider, rest

    # --- 退化为字符串切分（无清单时的兼容行为）--------------------------
    if "/" in text:
        provider, _, rest = text.partition("/")
        provider = provider.strip()
        rest = rest.strip()
        if provider and rest:
            return provider, rest
    return DEFAULT_PROVIDER, text


# ---------------------------------------------------------------------------
# 请求校验与归一化
# ---------------------------------------------------------------------------


def _require_str_array_or_str(value: Any, param: str) -> Any:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return value
    raise ApiError(f"{param} 必须是字符串或字符串数组", param=param)


def _normalize_content(content: Any, param: str, *, role: str) -> Any:
    """校验消息 content，支持字符串与多模态部件数组。"""
    if content is None:
        # 仅 assistant 携带 tool_calls 时允许为 null
        if role == "assistant":
            return None
        raise ApiError(f"{param} 不能为空（role={role}）", param=param)

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts: list[dict[str, Any]] = []
        for idx, part in enumerate(content):
            if not isinstance(part, dict):
                raise ApiError(f"{param}[{idx}] 必须是对象", param=param)
            ptype = part.get("type")
            if ptype not in VALID_PART_TYPES:
                raise ApiError(
                    f"{param}[{idx}].type 必须为 {'/'.join(VALID_PART_TYPES)}",
                    param=param,
                )
            if ptype == "text":
                if not isinstance(part.get("text"), str):
                    raise ApiError(f"{param}[{idx}].text 必须是字符串", param=param)
                parts.append({"type": "text", "text": part["text"]})
            else:  # image_url
                iu = part.get("image_url")
                if isinstance(iu, str):
                    parts.append({"type": "image_url", "image_url": {"url": iu}})
                elif isinstance(iu, dict) and isinstance(iu.get("url"), str):
                    parts.append({"type": "image_url", "image_url": {"url": iu["url"]}})
                else:
                    raise ApiError(
                        f"{param}[{idx}].image_url 需为字符串或包含 url 的对象",
                        param=param,
                    )
        if not parts:
            raise ApiError(f"{param} 不能是空数组", param=param)
        return parts

    raise ApiError(f"{param} 类型不受支持", param=param)


def _normalize_messages(messages: Any) -> list[dict[str, Any]]:
    if not isinstance(messages, list) or not messages:
        raise ApiError("messages 必须是非空数组", param="messages")

    normalized: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        param = f"messages[{idx}]"
        if not isinstance(msg, dict):
            raise ApiError(f"{param} 必须是对象", param=param)
        role = msg.get("role")
        if role not in VALID_ROLES:
            raise ApiError(
                f"{param}.role 必须为 {'/'.join(VALID_ROLES)}",
                param=f"{param}.role",
            )
        item: dict[str, Any] = {
            "role": role,
            "content": _normalize_content(msg.get("content"), f"{param}.content", role=role),
        }
        if role == "assistant" and msg.get("tool_calls") is not None:
            tool_calls = msg["tool_calls"]
            if not isinstance(tool_calls, list):
                raise ApiError(f"{param}.tool_calls 必须是数组", param=f"{param}.tool_calls")
            item["tool_calls"] = tool_calls
        if role == "tool":
            tool_call_id = msg.get("tool_call_id")
            if not isinstance(tool_call_id, str) or not tool_call_id:
                raise ApiError(
                    f"{param}.tool_call_id 在 role=tool 时必填",
                    param=f"{param}.tool_call_id",
                )
            item["tool_call_id"] = tool_call_id
        if role == "assistant" and msg.get("content") is None and not item.get("tool_calls"):
            raise ApiError(
                f"{param}.content 为 null 时必须同时提供 tool_calls",
                param=f"{param}.content",
            )
        normalized.append(item)
    return normalized


def _normalize_tools(tools: Any) -> list[dict[str, Any]] | None:
    if tools is None:
        return None
    if not isinstance(tools, list) or not tools:
        raise ApiError("tools 必须是非空数组", param="tools")
    result: list[dict[str, Any]] = []
    for idx, tool in enumerate(tools):
        param = f"tools[{idx}]"
        if not isinstance(tool, dict):
            raise ApiError(f"{param} 必须是对象", param=param)
        ttype = tool.get("type", "function")
        if ttype != "function":
            raise ApiError(f"{param}.type 目前仅支持 function", param=f"{param}.type")
        fn = tool.get("function")
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str) or not fn["name"]:
            raise ApiError(f"{param}.function.name 必填且为非空字符串", param=f"{param}.function.name")
        parameters = fn.get("parameters")
        if parameters is None:
            parameters = {"type": "object", "properties": {}}
        if not isinstance(parameters, dict):
            raise ApiError(f"{param}.function.parameters 必须是对象", param=f"{param}.function.parameters")
        result.append({
            "type": "function",
            "function": {
                "name": fn["name"],
                "description": fn.get("description") or "",
                "parameters": parameters,
            },
        })
    return result


def _normalize_tool_choice(tool_choice: Any) -> Any:
    if tool_choice is None:
        return None
    if isinstance(tool_choice, str):
        if tool_choice not in ("auto", "none", "required"):
            raise ApiError(
                "tool_choice 必须为 auto/none/required 或函数对象",
                param="tool_choice",
            )
        return tool_choice
    if isinstance(tool_choice, dict):
        fn = tool_choice.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            return tool_choice
        raise ApiError("tool_choice.function.name 必填", param="tool_choice")
    raise ApiError("tool_choice 类型不受支持", param="tool_choice")


def _require_temperature(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError("temperature 必须是数字", param="temperature")
    temp = float(value)
    if not (TEMP_EXCLUSIVE_MIN < temp < TEMP_EXCLUSIVE_MAX):
        raise ApiError(
            f"temperature 必须在开区间 ({TEMP_EXCLUSIVE_MIN:g}, {TEMP_EXCLUSIVE_MAX:g}) 内"
            "（上游实测 0 与 2 都会被拒绝）",
            param="temperature",
        )
    return temp


def _require_max_tokens(value: Any, ceiling: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError("max_tokens 必须是整数", param="max_tokens")
    if value < MAX_TOKENS_MIN:
        raise ApiError(f"max_tokens 必须 ≥ {MAX_TOKENS_MIN}", param="max_tokens")
    if value >= ceiling:
        raise ApiError(f"max_tokens 必须 < {ceiling}", param="max_tokens")
    return value


def _require_range(value: Any, param: str, low: float, high: float) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError(f"{param} 必须是数字", param=param)
    num = float(value)
    if not (low <= num <= high):
        raise ApiError(f"{param} 必须在 [{low:g}, {high:g}] 内", param=param)
    return num


def normalize_request(body: Any, *, max_tokens_ceiling: int,
                      providers: Any = None) -> dict[str, Any]:
    """校验并归一化 /v1/chat/completions 请求体。

    返回 {"provider","model","payload","stream"}，其中 payload 为上游可接受载荷。

    providers 为可选的服务商清单：传入后可把裸模型名正确反查到所属 provider。
    """
    if not isinstance(body, dict):
        raise ApiError("请求体必须是 JSON 对象")

    provider_id, model_id = split_model(body.get("model"), providers)
    messages = _normalize_messages(body.get("messages"))

    payload: dict[str, Any] = {
        "model": model_id,
        "messages": messages,
        "stream": bool(body.get("stream", False)),
    }

    temperature = _require_temperature(body.get("temperature"))
    if temperature is not None:
        payload["temperature"] = temperature

    top_p = _require_range(body.get("top_p"), "top_p", 0.0, 1.0)
    if top_p is not None:
        payload["top_p"] = top_p

    max_tokens = _require_max_tokens(
        body.get("max_tokens", body.get("max_completion_tokens")), max_tokens_ceiling
    )
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    stop = _require_str_array_or_str(body.get("stop"), "stop")
    if stop is not None:
        payload["stop"] = stop

    tools = _normalize_tools(body.get("tools"))
    if tools is not None:
        payload["tools"] = tools
        tool_choice = _normalize_tool_choice(body.get("tool_choice"))
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice

    preset = body.get("presence_penalty")
    if preset is not None:
        payload["presence_penalty"] = _require_range(preset, "presence_penalty", -2.0, 2.0)
    freq = body.get("frequency_penalty")
    if freq is not None:
        payload["frequency_penalty"] = _require_range(freq, "frequency_penalty", -2.0, 2.0)

    if isinstance(body.get("user"), str):
        payload["user"] = body["user"]

    # 透传少量非标准但常用的扩展字段（上游会忽略未知字段）
    for ext in ("response_format", "seed", "logit_bias"):
        if body.get(ext) is not None:
            payload[ext] = body[ext]

    # 透传推理强度/思考开关相关参数。
    # 湛卢客户端（agent-host.cjs）在模型选项中设置"推理强度"后，会把
    # reasoningEffort 转成 reasoning_effort / effort / thinking 系列字段
    # 发给 OpenAI 兼容端点。旧版本用白名单构造 payload 时丢弃了这些字段，
    # 导致用户在湛卢里调整推理强度完全无效、思考过程行为不受控。
    # 上游 MobileWork 代理同样透传未知字段给模型，因此这里原样放行。
    for ext in (
        "reasoning_effort",     # OpenAI / DeepSeek 惯例：none|minimal|low|medium|high|xhigh|max
        "reasoningEffort",      # 湛卢 AI SDK  camelCase 写法
        "effort",               # Codex 写法：low|medium|high|xhigh|max
        "thinking",             # {"type": "enabled"|"disabled"|"adaptive"}
        "enable_thinking",      # Qwen 系列布尔开关
        "thinking_budget",      # 部分厂商的思考预算（token 数）
        "chat_template_args",   # {"enable_thinking": bool}，Qwen3 模板参数
        "reasoning_split",      # 部分厂商要求把思考与正文分离返回
    ):
        if body.get(ext) is not None:
            payload[ext] = body[ext]

    return {
        "provider": provider_id,
        "model": model_id,
        "payload": payload,
        "stream": bool(payload["stream"]),
    }


# ---------------------------------------------------------------------------
# 响应构造（非流式）
# ---------------------------------------------------------------------------


def build_completion(
    result: dict[str, Any],
    *,
    model_id: str,
    provider_id: str,
    reasoning_enabled: bool = True,
) -> dict[str, Any]:
    """把上游结果封装为标准 OpenAI ChatCompletion 对象。"""
    message: dict[str, Any] = {
        "role": "assistant",
        "content": result.get("content") or "",
    }
    tool_calls = result.get("tool_calls") or []
    if tool_calls:
        message["tool_calls"] = tool_calls
        if not message["content"]:
            message["content"] = None
    reasoning = result.get("reasoning")
    if reasoning_enabled and isinstance(reasoning, str) and reasoning:
        # 扩展字段：保留思维链，标准客户端会忽略
        message["reasoning_content"] = reasoning

    finish = result.get("finish") or "stop"
    if tool_calls and finish == "stop":
        finish = "tool_calls"

    usage = result.get("usage") or {}
    return {
        "id": new_id("chatcmpl"),
        "object": "chat.completion",
        "created": now_ts(),
        "model": model_id,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish,
            }
        ],
        "usage": {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
        },
        "system_fingerprint": f"mw:{provider_id}",
    }


def build_completion_with_hint(
    result: dict[str, Any],
    *,
    model_id: str,
    provider_id: str,
) -> dict[str, Any]:
    """在空正文时补充可操作提示（沿用原 MCP 项目的产品化处理）。"""
    obj = build_completion(result, model_id=model_id, provider_id=provider_id)
    choice = obj["choices"][0]
    message = choice["message"]
    has_tool_calls = bool(message.get("tool_calls"))
    if not message.get("content") and not has_tool_calls:
        hint = "（模型未输出正文内容）"
        if choice.get("finish_reason") == "length":
            hint += (
                "原因：生成被 max_tokens 截断，额度可能全部消耗在思维链上。"
                "请调大 max_tokens（建议 4000 以上）后重试。"
            )
            if message.get("reasoning_content"):
                hint += "（思维链已保留在 reasoning_content 字段）"
        message["content"] = hint
    return obj


# ---------------------------------------------------------------------------
# 响应构造（流式）
# ---------------------------------------------------------------------------


def sse_pack(obj: dict[str, Any]) -> bytes:
    """把对象序列化为一条 SSE 数据帧。"""
    return f"data: {json.dumps(obj, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")


def sse_done() -> bytes:
    return b"data: [DONE]\n\n"


def stream_chunk(
    *,
    completion_id: str,
    model_id: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
    provider_id: str = DEFAULT_PROVIDER,
) -> dict[str, Any]:
    """构造一个流式分块（chat.completion.chunk）。"""
    return {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": now_ts(),
        "model": model_id,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
        "system_fingerprint": f"mw:{provider_id}",
    }


# ---------------------------------------------------------------------------
# /v1/models 构造
# ---------------------------------------------------------------------------


def build_model_list(providers: list[Any]) -> dict[str, Any]:
    """构造 OpenAI 风格的模型清单。

    每个 provider 及其模型都展开为独立条目，id 采用 "provider/model" 便于直接选用；
    同时提供 provider 的默认模型裸 id 作为便捷别名。
    """
    created = now_ts()
    data: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(mid: str, *, provider: Any = None, info: Any = None,
             alias: str = "") -> None:
        if mid in seen:
            return
        seen.add(mid)
        pid = getattr(provider, "provider_id", "") if provider else ""
        pname = getattr(provider, "display_name", "") if provider else ""
        display = getattr(info, "display_name", "") if info else ""
        ctx = getattr(info, "context", 0) if info else 0
        out_limit = getattr(info, "output_limit", 0) if info else 0
        modalities = list(getattr(info, "input_modalities", ()) or ("text",)) if info else ["text"]
        reasoning = bool(getattr(info, "reasoning", False)) if info else False
        item: dict[str, Any] = {
            "id": mid,
            "object": "model",
            "created": created,
            "owned_by": "mobilework",
            "provider": pid,
            "provider_name": pname,
            "model_name": display or (mid.split("/", 1)[-1] if "/" in mid else mid),
            "context_window": ctx or CONTEXT_WINDOW,
            "permission": [],
        }
        if out_limit:
            item["max_output_tokens"] = out_limit
        item["input_modalities"] = modalities
        if reasoning:
            item["reasoning"] = True
        if alias:
            item["alias_of"] = alias
        data.append(item)

    for p in providers:
        models = list(getattr(p, "models", ()) or ())
        info_map = getattr(p, "info_map", {}) or {}
        for m in models:
            _add(f"{p.provider_id}/{m}", provider=p, info=info_map.get(m))
        # 便捷别名：默认模型的裸 id 直接可用
        if models:
            _add(models[0], provider=p, info=info_map.get(models[0]),
                 alias=f"{p.provider_id}/{models[0]}")
        elif getattr(p, "provider_id", None) == DEFAULT_PROVIDER:
            _add(DEFAULT_MODEL, provider=p)

    if not data:
        _add(DEFAULT_MODEL)

    return {"object": "list", "data": data}
