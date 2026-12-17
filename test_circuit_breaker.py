"""v1.6.3 回归测试：上游登录态失效(401/403)熔断器。

覆盖：
- CLOSED 正常放行，成功清零，非鉴权失败不累计；
- 连续 401 达到阈值 → OPEN，冷却期内快速失败（permit=False）；
- 冷却结束 → HALF_OPEN，只放行阈值个探测请求；
- 半开失败 → 重新 OPEN；半开成功 → CLOSED；
- disabled 时全部放行；
- 配置键入白名单、Settings 读取、server.build_settings 透传。
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import circuit_breaker as cb
import config as cfg


class _Clock:
    """可推进的假时钟。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestCircuitBreaker(unittest.TestCase):
    def test_closed_permits_and_success_resets(self):
        c = _Clock()
        b = cb.AuthCircuitBreaker(enabled=True, threshold=3, cooldown=10.0,
                                  half_open_limit=1, now=c)
        self.assertTrue(b.permit())
        b.report_failure(auth_failure=True)
        b.report_failure(auth_failure=True)
        self.assertFalse(b.is_open)  # 未达阈值
        b.report_success()           # 成功清零
        b.report_failure(auth_failure=True)
        self.assertEqual(b.snapshot()["fail_count"], 1)

    def test_non_auth_failure_not_counted(self):
        c = _Clock()
        b = cb.AuthCircuitBreaker(enabled=True, threshold=3, cooldown=10.0,
                                  half_open_limit=1, now=c)
        for _ in range(10):
            b.report_failure(auth_failure=False)
        self.assertFalse(b.is_open)
        self.assertEqual(b.snapshot()["fail_count"], 0)

    def test_unavailable_failure_counts_and_opens(self):
        """v1.6.7 / P1：client_not_running（上游不可达/半死）累计并触发熔断。"""
        c = _Clock()
        b = cb.AuthCircuitBreaker(enabled=True, threshold=3, cooldown=10.0,
                                  half_open_limit=1, now=c)
        b.report_failure(auth_failure=False, unavailable_failure=True)
        b.report_failure(auth_failure=False, unavailable_failure=True)
        self.assertFalse(b.is_open)  # 未达阈值
        b.report_failure(auth_failure=False, unavailable_failure=True)
        self.assertEqual(b.snapshot()["state"], "open")
        self.assertFalse(b.permit())  # 熔断期间快速失败

    def test_mixed_auth_and_unavailable_counts(self):
        """v1.6.7 / P1：401 与 client_not_running 混合失败共同累计。"""
        c = _Clock()
        b = cb.AuthCircuitBreaker(enabled=True, threshold=3, cooldown=10.0,
                                  half_open_limit=1, now=c)
        b.report_failure(auth_failure=True)
        b.report_failure(auth_failure=False, unavailable_failure=True)
        b.report_failure(auth_failure=False, unavailable_failure=True)
        self.assertEqual(b.snapshot()["state"], "open")

    def test_general_upstream_error_still_not_counted(self):
        """v1.6.7 / P1：非鉴权、非不可用的 general 错误（如 502）仍不累计。"""
        c = _Clock()
        b = cb.AuthCircuitBreaker(enabled=True, threshold=3, cooldown=10.0,
                                  half_open_limit=1, now=c)
        for _ in range(10):
            b.report_failure(auth_failure=False, unavailable_failure=False)
        self.assertFalse(b.is_open)
        self.assertEqual(b.snapshot()["fail_count"], 0)

    def test_threshold_opens_and_permits_denied(self):
        c = _Clock()
        b = cb.AuthCircuitBreaker(enabled=True, threshold=3, cooldown=10.0,
                                  half_open_limit=1, now=c)
        b.report_failure(auth_failure=True)
        b.report_failure(auth_failure=True)
        b.report_failure(auth_failure=True)
        snap = b.snapshot()
        self.assertEqual(snap["state"], "open")
        self.assertTrue(b.is_open)
        self.assertFalse(b.permit())   # 冷却期内拒绝
        # 冷却还未结束，状态保持 open（时间未推进）
        self.assertEqual(b.snapshot()["state"], "open")
        # 快速失败错误
        err = b.quick_fail_error()
        self.assertEqual(err.http_status, 503)
        self.assertEqual(err.code, "auth_circuit_open")

    def test_cooldown_elapses_to_half_open(self):
        c = _Clock()
        b = cb.AuthCircuitBreaker(enabled=True, threshold=2, cooldown=10.0,
                                  half_open_limit=2, now=c)
        b.report_failure(auth_failure=True)
        b.report_failure(auth_failure=True)
        self.assertEqual(b.snapshot()["state"], "open")
        c.advance(10.0)                 # 冷却结束
        # is_open 触发状态迁移到 half_open
        self.assertFalse(b.is_open)
        self.assertEqual(b.snapshot()["state"], "half_open")
        # 半开放行 half_open_limit 个
        self.assertTrue(b.permit())
        self.assertTrue(b.permit())
        self.assertFalse(b.permit())    # 超出放行数，拒绝
        # 探测成功 → 闭合
        b.report_success()
        self.assertEqual(b.snapshot()["state"], "closed")
        self.assertTrue(b.permit())

    def test_half_open_failure_reopens(self):
        c = _Clock()
        b = cb.AuthCircuitBreaker(enabled=True, threshold=2, cooldown=5.0,
                                  half_open_limit=1, now=c)
        b.report_failure(auth_failure=True)
        b.report_failure(auth_failure=True)
        c.advance(5.0)
        self.assertFalse(b.is_open)     # → half_open
        self.assertTrue(b.permit())     # 放行一个探测
        b.report_failure(auth_failure=True)  # 探测失败
        self.assertEqual(b.snapshot()["state"], "open")
        self.assertFalse(b.permit())

    def test_disabled_always_permits(self):
        c = _Clock()
        b = cb.AuthCircuitBreaker(enabled=False, threshold=2, cooldown=5.0,
                                  half_open_limit=1, now=c)
        for _ in range(20):
            b.report_failure(auth_failure=True)
        self.assertTrue(b.permit())
        self.assertFalse(b.is_open)
        self.assertEqual(b.snapshot()["state"], "closed")

    def test_configure_breaker_rebuilds_global(self):
        cb.configure_breaker(enabled=True, threshold=4, cooldown=3.0,
                             half_open_limit=1)
        b = cb.get_breaker()
        self.assertEqual(b.threshold, 4)
        self.assertEqual(b.cooldown, 3.0)


class TestCircuitBreakerConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_dir = cfg.config_dir
        cfg.config_dir = lambda: Path(self._tmp.name)
        cfg.invalidate_config_cache()
        self._env = {k: os.environ.pop(k, None) for k in (
            "MW_CIRCUIT_BREAKER_ENABLED", "MW_CIRCUIT_BREAKER_THRESHOLD",
            "MW_CIRCUIT_BREAKER_COOLDOWN", "MW_CIRCUIT_BREAKER_HALF_OPEN_LIMIT")}

    def tearDown(self):
        cfg.config_dir = self._orig_dir
        cfg.invalidate_config_cache()
        for k, v in self._env.items():
            if v is not None:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_keys_in_persistent(self):
        for k in ("circuit_breaker_enabled", "circuit_breaker_threshold",
                  "circuit_breaker_cooldown", "circuit_breaker_half_open_limit"):
            self.assertIn(k, cfg.PERSISTENT_KEYS)

    def test_settings_reads_file_values(self):
        cfg.save_config_file({
            "circuit_breaker_enabled": True,
            "circuit_breaker_threshold": 7,
            "circuit_breaker_cooldown": 45.0,
            "circuit_breaker_half_open_limit": 2,
        })
        s = cfg.Settings()
        self.assertTrue(s.circuit_breaker_enabled)
        self.assertEqual(s.circuit_breaker_threshold, 7)
        self.assertEqual(s.circuit_breaker_cooldown, 45.0)
        self.assertEqual(s.circuit_breaker_half_open_limit, 2)

    def test_build_settings_keeps_file_values(self):
        import server
        cfg.save_config_file({"circuit_breaker_threshold": 8,
                              "circuit_breaker_cooldown": 30.0})
        args = argparse.Namespace(host=None, port=None,
                                  require_auth=False, no_cors=False)
        s = server.build_settings(args)
        self.assertEqual(s.circuit_breaker_threshold, 8)
        self.assertEqual(s.circuit_breaker_cooldown, 30.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
