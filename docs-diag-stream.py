"""验证修复的完整性：流式、completions、客户端库调用。

只读测试，不影响运行中的客户端。
"""

import json
import sys
import urllib.request

sys.path.insert(0, r"D:\MobileWork\2026-11-26-17-19-41\mobilework-openai-api")

BASE = "http://127.0.0.1:8788"
MODELS = ["dsv4-flash-hn", "moma/coding-auto", "dsv4.1-flash-vip", "moma-vip-dsv4-flash"]

print("=" * 66)
print("验证修复完整性")
print("=" * 66)


def post(path, body, timeout=300):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")
    except Exception as e:
        return 0, str(e)


# 1) 流式
print("\n[1] 流式调用（每个模型）")
for m in MODELS:
    data = json.dumps({"model": m, "messages": [{"role": "user", "content": "数到3"}],
                       "max_tokens": 400, "stream": True}).encode()
    req = urllib.request.Request(BASE + "/v1/chat/completions", data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        chunks = 0
        text = []
        with urllib.request.urlopen(req, timeout=300) as r:
            buf = b""
            while True:
                c = r.read1(4096) if hasattr(r, "read1") else r.read(4096)
                if not c:
                    break
                buf += c
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line.startswith(b"data:"):
                        continue
                    p = line[5:].strip().decode("utf-8", "replace")
                    if p == "[DONE]":
                        continue
                    try:
                        o = json.loads(p)
                    except Exception:
                        continue
                    for ch in o.get("choices") or []:
                        d = ch.get("delta") or {}
                        if d.get("content"):
                            chunks += 1
                            text.append(d["content"])
        print(f"     [OK] {m}: {chunks} 帧, 内容={''.join(text).strip()[:24]!r}")
    except Exception as e:
        print(f"     [ERR] {m}: {e}")

# 2) 旧版 completions
print("\n[2] 旧版 /v1/completions")
for m in MODELS[:2]:
    st, raw = post("/v1/completions", {"model": m, "prompt": "回复OK", "max_tokens": 400})
    if st == 200:
        o = json.loads(raw)
        print(f"     [OK] {m}: object={o.get('object')} text={o['choices'][0]['text'].strip()[:20]!r}")
    else:
        print(f"     [HTTP_{st}] {m}: {raw[:120]}")

# 3) 客户端库调用（走 mwclient 的 ApiClient）
print("\n[3] 客户端 ApiClient 调用")
sys.path.insert(0, r"D:\MobileWork\2026-11-26-17-19-41\mobilework-client")
from mwclient.api_client import ApiClient  # noqa: E402
cli = ApiClient(BASE, timeout=300)
models = cli.list_models()
print(f"     list_models 返回 {len(models)} 个")
for m in MODELS:
    r = cli.chat([{"role": "user", "content": "回复OK"}], model=m, max_tokens=400)
    print(f"     [{'OK' if r.ok else 'ERR'}] {m}: "
          f"{r.content.strip()[:20]!r}" if r.ok else f"     [ERR] {m}: {r.error[:80]}")

print("\n" + "=" * 66)
print("验证完成")
print("=" * 66)
