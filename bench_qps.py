"""高吞吐压测：回答「每秒能支撑多少请求（QPS）」。

两种模式：
- keep-alive 长连（连接池）：N 个线程各自持有一条 HTTP/1.1 长连接，持续发请求。
  衡量服务器在连接复用下的真实处理吞吐上限（服务端线程/CPU/GIL 瓶颈）。
- 短连接（每请求新建 TCP 连接）：模拟无连接池的客户端（如每次 urllib 直连）。
  衡量「新建连接 + 建连握手 + 请求处理」组合的能力上限。

用法：
    python bench_qps.py --base http://127.0.0.1:8789 --endpoint /ready \
        --mode keepalive --threads 200 --total 50000
    python bench_qps.py --endpoint /v1/models --mode shortlive --threads 300 --total 30000
"""
from __future__ import annotations

import argparse
import http.client
import json
import sys
import threading
import time
import urllib.request

SHARED: dict = {}  # 跨线程简单共享（并行阶段计数）


def bench_keepalive(base: str, path: str, threads: int, total: int,
                    timeout: float) -> dict:
    """每线程持一条长连接，连续请求直到完成 total 个。"""
    host, port = base.split("//")[1].split(":")
    port = int(port)
    counter = [0]
    errors = [0]
    lock = threading.Lock()
    g_start = time.perf_counter()

    def worker() -> None:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            while True:
                with lock:
                    if counter[0] >= total:
                        break
                    counter[0] += 1
                try:
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    data = resp.read()
                    if resp.status != 200:
                        with lock:
                            errors[0] += 1
                except Exception:  # noqa: BLE001
                    with lock:
                        errors[0] += 1
                    # 连接可能已坏，重建
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                    conn = http.client.HTTPConnection(host, port, timeout=timeout)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    ts = [threading.Thread(target=worker, daemon=True) for _ in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    elapsed = time.perf_counter() - g_start
    done = counter[0] - errors[0]
    return {"done": done, "errors": errors[0], "elapsed": elapsed,
            "qps": done / elapsed if elapsed > 0 else 0}


def bench_shortlive(base: str, path: str, threads: int, total: int,
                    timeout: float) -> dict:
    """每请求新建连接（urllib 直连），多线程并行发 total 个。"""
    counter = [0]
    errors = [0]
    lock = threading.Lock()
    g_start = time.perf_counter()

    def worker() -> None:
        while True:
            with lock:
                if counter[0] >= total:
                    break
                counter[0] += 1
            try:
                with urllib.request.urlopen(base + path, timeout=timeout) as resp:
                    resp.read()
            except Exception:  # noqa: BLE001
                with lock:
                    errors[0] += 1

    ts = [threading.Thread(target=worker, daemon=True) for _ in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    elapsed = time.perf_counter() - g_start
    done = counter[0] - errors[0]
    return {"done": done, "errors": errors[0], "elapsed": elapsed,
            "qps": done / elapsed if elapsed > 0 else 0}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8789")
    ap.add_argument("--endpoint", default="/ready", help="/ready 或 /v1/models 等")
    ap.add_argument("--mode", choices=["keepalive", "shortlive"], default="keepalive")
    ap.add_argument("--threads", type=int, default=200)
    ap.add_argument("--total", type=int, default=50000)
    ap.add_argument("--timeout", type=float, default=10.0)
    args = ap.parse_args()

    print(f"== {args.mode} 模式 {args.base}{args.endpoint} ==")
    print(f"   线程数 {args.threads}，总请求 {args.total}")
    t0 = time.perf_counter()
    if args.mode == "keepalive":
        r = bench_keepalive(args.base, args.endpoint, args.threads, args.total, args.timeout)
    else:
        r = bench_shortlive(args.base, args.endpoint, args.threads, args.total, args.timeout)
    wall = time.perf_counter() - t0
    print(f"   完成 {r['done']}，失败 {r['errors']}，耗时 {r['elapsed']:.2f}s"
          f"（含线程启动 {wall:.2f}s）")
    print(f"   吞吐 ≈ {r['qps']:,.0f} req/s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
