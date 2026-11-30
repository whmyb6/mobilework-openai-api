"""排查：逐个模型调用测试（只读，不影响服务端与客户端）。

直接向运行中的服务端发请求，记录每个模型的真实结果与错误。
"""

import json
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8788"


def post(path, body, timeout=300):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, raw, time.time() - t0
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace"), time.time() - t0
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}", time.time() - t0


def get(path, timeout=30):
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"


print("=" * 70)
print("排查：为什么只有 auto 能用")
print("=" * 70)

# 1) 列出服务端返回的全部模型 ID
status, raw = get("/v1/models")
ids = [m["id"] for m in json.loads(raw)["data"]]
print(f"\n[1] /v1/models 返回 {len(ids)} 个 ID：")
for i in ids:
    print(f"     {i}")

# 2) 逐个调用
print(f"\n[2] 逐个调用测试（prompt 很短，max_tokens=600）")
results = {}
for mid in ids:
    st, raw, el = post("/v1/chat/completions", {
        "model": mid,
        "messages": [{"role": "user", "content": "回复：可用"}],
        "max_tokens": 600,
    })
    if st == 200:
        try:
            obj = json.loads(raw)
            choice = obj["choices"][0]
            content = (choice["message"].get("content") or "").strip()
            finish = choice.get("finish_reason")
            results[mid] = ("OK", f"{content[:24]!r} finish={finish} {el:.1f}s")
        except Exception as exc:  # noqa: BLE001
            results[mid] = ("PARSE_ERR", f"{exc}: {raw[:120]}")
    else:
        try:
            err = json.loads(raw).get("error", {})
            msg = f"{err.get('message')} | type={err.get('type')} code={err.get('code')} param={err.get('param')}"
        except Exception:  # noqa: BLE001
            msg = raw[:200]
        results[mid] = (f"HTTP_{st}", f"{msg} [{el:.1f}s]")
    tag, detail = results[mid]
    print(f"     [{tag}] {mid}")
    print(f"           {detail}")

# 3) 汇总
print(f"\n[3] 汇总")
ok = [k for k, v in results.items() if v[0] == "OK"]
bad = [k for k, v in results.items() if v[0] != "OK"]
print(f"     成功 {len(ok)}：{ok}")
print(f"     失败 {len(bad)}：{bad}")
