"""mobilework-openai-api 并发压测脚本（纯标准库）。

分两类端点评估：
- 无算力端点（/ready、/v1/models）：评估 HTTP 层（ThreadingHTTPServer）的并发承载
- 真实对话端点（/v1/chat/completions，极短输出）：评估上游模型通道的并发表现

用法：
    python bench_concurrency.py --base http://127.0.0.1:8788
    python bench_concurrency.py --concurrency 5,20,50,100 --model auto
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

BASE = "http://127.0.0.1:8788"


@dataclass
class Sample:
    ok: bool
    ms: float
    status: int = 0
    note: str = ""


@dataclass
class Report:
    endpoint: str
    concurrency: int
    total: int
    samples: list[Sample] = field(default_factory=list)

    @property
    def ok_count(self) -> int:
        return sum(1 for s in self.samples if s.ok)

    @property
    def ok_rate(self) -> float:
        return self.ok_count / max(len(self.samples), 1)

    @property
    def latencies(self) -> list[float]:
        return sorted(s.ms for s in self.samples if s.ok)

    def summary(self) -> dict:
        lats = self.latencies
        return {
            "endpoint": self.endpoint,
            "concurrency": self.concurrency,
            "total": len(self.samples),
            "success": self.ok_count,
            "ok_rate": round(self.ok_rate * 100, 1),
            "p50_ms": round(statistics.median(lats), 1) if lats else None,
            "p95_ms": round(lats[int(len(lats) * 0.95) - 1], 1) if lats else None,
            "p99_ms": round(lats[int(len(lats) * 0.99) - 1], 1) if lats else None,
            "max_ms": round(max(lats), 1) if lats else None,
            "qps": round(len(lats) / max((sum(s.ms for s in self.samples) /
                                          max(len(self.samples), 1)) / 1000, 1e-9), 1),
        }


def http_json(method: str, url: str, body: dict | None = None,
              timeout: float = 120.0) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"raw": raw[:200]}
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def run_bench(base: str, endpoint: str, concurrency: int, total: int,
              body: dict | None, timeout: float) -> Report:
    report = Report(endpoint=endpoint, concurrency=concurrency, total=total)

    def one(_):
        start = time.perf_counter()
        try:
            if body is not None:
                status, _ = http_json("POST", base + endpoint, body, timeout)
            else:
                status, _ = http_json("GET", base + endpoint, None, timeout)
            report.samples.append(Sample(ok=200 <= status < 500, ms=(time.perf_counter() - start) * 1000,
                                         status=status))
        except Exception as exc:  # noqa: BLE001
            report.samples.append(Sample(ok=False, ms=(time.perf_counter() - start) * 1000,
                                         note=str(exc)[:120]))

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(one, i) for i in range(total)]
        for f in as_completed(futures):
            f.result()
    return report


def run_chat_bench(base: str, concurrency: int, total: int, model: str, timeout: float) -> Report:
    url = base + "/v1/chat/completions"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "只回复两个字：收到"}],
        "max_tokens": 32,
        "stream": False,
    }
    report = Report(endpoint="/v1/chat/completions", concurrency=concurrency, total=total)

    def one(_):
        start = time.perf_counter()
        try:
            status, obj = http_json("POST", url, body, timeout)
            ok = status == 200 and bool((obj.get("choices") or [{}])[0].get("message", {}).get("content"))
            report.samples.append(Sample(ok=ok, ms=(time.perf_counter() - start) * 1000,
                                         status=status))
        except Exception as exc:  # noqa: BLE001
            report.samples.append(Sample(ok=False, ms=(time.perf_counter() - start) * 1000,
                                         note=str(exc)[:120]))

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for f in as_completed([pool.submit(one, i) for i in range(total)]):
            f.result()
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="mobilework-openai-api 并发压测")
    ap.add_argument("--base", default=BASE, help=f"服务地址（默认 {BASE}）")
    ap.add_argument("--concurrency", default="5,20,50", help="并发档位，逗号分隔")
    ap.add_argument("--total", type=int, default=100, help="每档总请求数")
    ap.add_argument("--chat-concurrency", default="1,2,4", help="真实对话并发档位")
    ap.add_argument("--chat-total", type=int, default=6, help="每档对话请求数（慎用：消耗算力）")
    ap.add_argument("--model", default="auto", help="对话使用的模型")
    ap.add_argument("--chat-timeout", type=float, default=180.0, help="对话请求超时")
    args = ap.parse_args()

    base_url = args.base.rstrip("/")

    # 0) 前置检查
    print(f"== 前置检查 {base_url} ==")
    try:
        status, obj = http_json("GET", base_url + "/ready", None, 5)
        print(f"  /ready -> {status} {obj.get('status')}")
    except Exception as exc:  # noqa: BLE001
        print(f"  /ready 失败：{exc}")
        print("请确认服务已启动。")
        return 1

    results: list[dict] = []
    print("\n== HTTP 层并发测试（/ready、/v1/models，不消耗算力）==")
    for ep in ("/ready", "/v1/models"):
        for c in [int(x) for x in args.concurrency.split(",") if x.strip()]:
            rep = run_bench(base_url, ep, c, args.total, None, 10)
            s = rep.summary()
            results.append(s)
            print(f"  {ep} 并发{c:>4}  成功 {s['success']:>3}/{s['total']} "
                  f"({s['ok_rate']}%)  p50={s['p50_ms']}ms p95={s['p95_ms']}ms "
                  f"p99={s['p99_ms']}ms max={s['max_ms']}ms qps≈{s['qps']}")

    print("\n== 真实对话并发测试（/v1/chat/completions，消耗少量算力）==")
    print("  注意：该测试会真实调用上游模型通道。")
    for c in [int(x) for x in args.chat_concurrency.split(",") if x.strip()]:
        rep = run_chat_bench(base_url, c, args.chat_total, args.model, args.chat_timeout)
        s = rep.summary()
        results.append(s)
        fail_notes = [x.note for x in rep.samples if not x.ok and x.note][:3]
        print(f"  chat 并发{c:>3}  成功 {s['success']:>3}/{s['total']} "
              f"({s['ok_rate']}%)  p50={s['p50_ms']}ms p95={s['p95_ms']}ms "
              f"max={s['max_ms']}ms")
        for n in fail_notes:
            print(f"      失败示例：{n}")

    print("\n== 汇总 ==")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
