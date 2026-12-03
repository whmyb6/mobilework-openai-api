"""一键测试 moma 平台各模型的图片识别能力。

用法：
    python test_vision_models.py

前提：
    mobilework-openai-api 服务已在 8788 端口运行。

原理：
    向每个模型发送一张带 base64 图片的多模态请求，
    根据返回结果判断是否支持图片识别。
"""

from __future__ import annotations

import json
import time
import urllib.request
import urllib.error

BASE_URL = "http://127.0.0.1:8788/v1/chat/completions"

MODELS = [
    "moma/kimi-k3",
    "moma/glm-5.3",
    "moma/glm-5.3-flash",
]

TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
    "nGP4z8DwHwAEOQF0XKf3WAAAAABJRU5ErkJggg=="
)


def build_request_body(model: str) -> dict:
    return {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "请描述这张图片的内容，用一个词回答。",
                    },
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/png;base64,{TINY_PNG_B64}",
                        },
                    },
                ],
            }
        ],
        "max_tokens": 200,
    }


def test_model(model: str, timeout: float = 60.0) -> dict:
    body = json.dumps(build_request_body(model)).encode("utf-8")
    req = urllib.request.Request(
        BASE_URL,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    result = {
        "model": model,
        "supported": None,
        "status_code": None,
        "response_text": "",
        "error": None,
        "elapsed": 0.0,
    }

    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result["status_code"] = resp.status
            raw = resp.read().decode("utf-8")
            result["response_text"] = raw
            data = json.loads(raw)

            choices = data.get("choices", [])
            if choices:
                content = choices[0].get("message", {}).get("content", "")
                if content:
                    result["supported"] = True
                    result["response_text"] = content[:200]
                else:
                    result["supported"] = False
                    result["error"] = "返回内容为空"
            else:
                result["supported"] = False
                result["error"] = "无 choices 返回"

    except urllib.error.HTTPError as e:
        result["status_code"] = e.code
        err_body = e.read().decode("utf-8", errors="replace")
        result["response_text"] = err_body[:500]
        result["supported"] = False
        result["error"] = f"HTTP {e.code}"

        lower = err_body.lower()
        if any(kw in lower for kw in [
            "image", "vision", "multimodal", "not support", "unsupported",
        ]):
            result["error"] = f"HTTP {e.code}，明确不支持图片输入"

    except urllib.error.URLError as e:
        result["error"] = f"连接失败: {e.reason}"
        result["supported"] = None
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["supported"] = None

    result["elapsed"] = round(time.perf_counter() - t0, 2)
    return result


def main() -> int:
    print("=" * 60)
    print("moma 模型图片识别能力一键测试")
    print(f"API 地址: {BASE_URL}")
    print(f"测试模型: {', '.join(MODELS)}")
    print("=" * 60)
    print()

    results = []
    for model in MODELS:
        print(f"正在测试 {model} ...", end=" ", flush=True)
        r = test_model(model)
        results.append(r)

        if r["supported"] is True:
            tag = "✅ 支持"
        elif r["supported"] is False:
            tag = "❌ 不支持"
        else:
            tag = "❓ 无法判断"

        detail = r.get("error") or r.get("response_text", "")[:80]
        print(f"{tag}  ({r['elapsed']}s)")
        if detail:
            print(f"   └─ {detail}")
        print()

    print("=" * 60)
    print("汇总结果")
    print("-" * 60)
    fmt = "{:<30} {:<10} {:<10} {}"
    print(fmt.format("模型", "结果", "耗时", "备注"))
    print("-" * 60)
    for r in results:
        if r["supported"] is True:
            status = "✅ 支持"
        elif r["supported"] is False:
            status = "❌ 不支持"
        else:
            status = "❓ 未知"
        note = (r.get("error") or "")[:40]
        print(fmt.format(r["model"], status, f"{r['elapsed']}s", note))
    print("=" * 60)

    statuses = [r["supported"] for r in results]
    if all(s is True for s in statuses):
        return 0
    elif all(s is None for s in statuses):
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
