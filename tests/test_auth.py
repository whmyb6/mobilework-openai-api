"""鉴权与限额专项测试：验证 API Key 校验与请求体上限。

运行：
    python tests/test_auth.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from mock_upstream import MockUpstream  # noqa: E402

PASSED = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED.append(f"{name} {detail}")
        print(f"  [FAIL] {name} {detail}")


def http(method, url, body=None, headers=None, timeout=30, raw=None):
    hdrs = dict(headers or {})
    data = None
    if raw is not None:
        data = raw if isinstance(raw, bytes) else raw.encode()
    elif body is not None:
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_service(port: int, env_extra: dict[str, str]):
    env = dict(os.environ)
    env.update(env_extra)
    env["PYTHONUTF8"] = "1"
    log_path = os.path.join(ROOT, "_auth_service.log")
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "server.py", "--port", str(port), "--require-auth"],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    return proc, log, log_path


def wait_ready(base: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _, _ = http("GET", f"{base}/health", timeout=3)
            if status in (200, 401, 503):
                return True
        except Exception:  # noqa: BLE001
            time.sleep(0.3)
    return False


def main() -> int:
    print("=" * 62)
    print("鉴权与限额专项测试")
    print("=" * 62)

    port = free_port()
    with MockUpstream("normal") as mock:
        env = {
            "MOBILEWORK_PROXY_PORT": str(mock.port),
            "MW_API_KEYS": "sk-test-key-1,sk-test-key-2",
            "MW_MAX_BODY_BYTES": "2048",
            "MOBILEWORK_TIMEOUT": "60",
        }
        proc, log, log_path = start_service(port, env)
        base = f"http://127.0.0.1:{port}"
        try:
            if not wait_ready(base):
                print("服务未就绪：")
                print(open(log_path, encoding="utf-8", errors="replace").read()[-1500:])
                return 1

            print("\n== 未带密钥 ==")
            status, _, raw = http("POST", f"{base}/v1/chat/completions", {
                "model": "auto", "messages": [{"role": "user", "content": "x"}]})
            check("无密钥 → 401", status == 401, f"status={status}")
            check("无密钥错误类型", json.loads(raw)["error"]["type"] == "authentication_error")
            check("无密钥错误码", json.loads(raw)["error"]["code"] == "invalid_api_key")

            print("\n== 错误密钥 ==")
            status, _, _ = http("POST", f"{base}/v1/chat/completions",
                                {"model": "auto", "messages": [{"role": "user", "content": "x"}]},
                                {"Authorization": "Bearer wrong-key"})
            check("错误密钥 → 401", status == 401, f"status={status}")

            print("\n== 正确密钥 ==")
            status, _, raw = http("POST", f"{base}/v1/chat/completions",
                                  {"model": "auto", "messages": [{"role": "user", "content": "x"}]},
                                  {"Authorization": "Bearer sk-test-key-1"})
            check("密钥 1 → 200", status == 200, f"status={status}")

            status, _, _ = http("GET", f"{base}/v1/models",
                                headers={"Authorization": "Bearer sk-test-key-2"})
            check("密钥 2 可访问 models → 200", status == 200)

            print("\n== X-API-Key 头兼容 ==")
            status, _, _ = http("GET", f"{base}/health", headers={"X-API-Key": "sk-test-key-1"})
            check("X-API-Key 兼容 → 200", status == 200, f"status={status}")

            print("\n== 请求体上限 ==")
            big = json.dumps({
                "model": "auto",
                "messages": [{"role": "user", "content": "x" * 5000}],
            })
            status, _, raw = http("POST", f"{base}/v1/chat/completions", raw=big,
                                  headers={"Authorization": "Bearer sk-test-key-1"})
            check("超大请求体 → 413", status == 413, f"status={status}")
            check("413 错误码", json.loads(raw)["error"]["code"] == "payload_too_large")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:  # noqa: BLE001
                proc.kill()
            log.close()
            mock.close()

    print("\n" + "=" * 62)
    print(f"通过 {PASSED} 项，失败 {len(FAILED)} 项")
    for f in FAILED:
        print(f"  - {f}")
    print("=" * 62)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
