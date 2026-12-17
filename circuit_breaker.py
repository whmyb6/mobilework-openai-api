"""上游登录态失效熔断器 —— 防止 401 鉴权风暴打爆上游与日志。

背景（v1.6.3）：
日志分析发现 12-09 10:01-10:44 曾出现 **59,204 条 401 风暴**（上游 MobileWork
登录会话失效后，数十个调用方高频重试，43 分钟堆出近 6 万条失败请求，占当月
日志 47%）。根源是客户端登录态失效，但无熔断时所有调用方会无限重试放大故障。

本模块实现经典断路器：
- CLOSED（正常）：所有请求直通上游；上游返回 401/403（登录态失效）计数加一，
  连续达到阈值 → 进入 OPEN。
- OPEN（熔断）：冷却期内**快速失败**，直接返回 503 故障，不压上游，也不写
  详细日志（防止风暴刷爆磁盘）。冷却结束后 → HALF_OPEN。
- HALF_OPEN（半开）：只放行少量请求（默认 1）探测上游；成功 → CLOSED 并清零，
  失败 → 回到 OPEN 重新计时。

设计要点：
- 针对两类失败触发熔断（v1.6.7 扩展）：
  1. 登录态失效（401/403）—— auth_failure；
  2. 上游不可用 client_not_running（端口不可达/连接失败/半死超时）——
     unavailable_failure。半死时端口可连但 chat 卡死，若不熔断，所有
     调用方反复慢探测、大面积 503（2026-12-16 故障即此情形）。
  其它错误（502/500 等general 上游错误）不触发熔断，避免瞬时抖动被拦截。
- 线程安全（Lock）；所有时间用 wall clock，进程内单例。
- 熔断期间快速失败的异常类型：UpstreamError(http_status=503,
  error_type="auth_circuit_open")，客户端可感知为"暂时不可用"。
"""

from __future__ import annotations

import threading
import time
from typing import Callable

from mw_upstream import UpstreamError


class CircuitOpenError(UpstreamError):
    """熔断打开时的快速失败错误（HTTP 503，标识 code=auth_circuit_open）。"""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            http_status=503,
            error_type="service_unavailable",
            code="auth_circuit_open",
        )


class AuthCircuitBreaker:
    """针对上游登录态失效(401/403)的线程安全熔断器。"""

    def __init__(
        self,
        *,
        enabled: bool = True,
        threshold: int = 5,
        cooldown: float = 60.0,
        half_open_limit: int = 1,
        now: Callable[[], float] = time.monotonic,
        on_open: Callable[[int], None] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self.enabled = enabled
        self.threshold = max(2, int(threshold))
        self.cooldown = max(1.0, float(cooldown))
        self.half_open_limit = max(1, int(half_open_limit))
        self._now = now
        self._on_open = on_open
        self._on_close = on_close

        self._lock = threading.Lock()
        # 状态：closed / open / half_open
        self.state = "closed"
        self._fail_count = 0          # 连续 401 计数（closed 态）
        self._opened_at = 0.0         # 进入 OPEN 的时刻
        self._half_allowed = 0        # HALF_OPEN 已放行次数

    # -- 查询 --------------------------------------------------------------

    @property
    def is_open(self) -> bool:
        """当前是否处于熔断打开状态（OPEN 且未过冷却）。"""
        if not self.enabled:
            return False
        with self._lock:
            if self.state != "open":
                return False
            if self._now() - self._opened_at >= self.cooldown:
                # 冷却结束 → 进入半开
                self._transition_to_half_open_locked()
            return self.state == "open"

    def _transition_to_half_open_locked(self) -> None:
        self.state = "half_open"
        self._half_allowed = 0

    # -- 客户端调用前检查 --------------------------------------------------

    def permit(self) -> bool:
        """请求是否允许真正调用上游。

        返回 False 表示应快速失败（熔断 OPEN 或 HALF_OPEN 放行名额已满）。
        """
        if not self.enabled:
            return True
        with self._lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if self._now() - self._opened_at >= self.cooldown:
                    self._transition_to_half_open_locked()
                else:
                    return False
            # half_open：只放行有限数量的探测请求
            if self.state == "half_open":
                if self._half_allowed < self.half_open_limit:
                    self._half_allowed += 1
                    return True
                return False
            return True

    # -- 调用结果上报 ------------------------------------------------------

    def report_success(self) -> None:
        """上游调用成功：半开→闭合，闭合保持并清零连续失败计数。"""
        if not self.enabled:
            return
        with self._lock:
            if self.state == "half_open":
                self.state = "closed"
                self._fail_count = 0
                if self._on_close:
                    self._on_close()
            elif self.state == "closed":
                self._fail_count = 0

    def report_failure(
        self, *, auth_failure: bool, unavailable_failure: bool = False
    ) -> None:
        """上游调用失败上报。

        v1.6.7 / P1：除登录态失效(401/403)外，新增「上游不可用」
        （client_not_running：端口不可达/连接失败/半死超时）也计入熔断计数，
        防止半死状态下所有调用方反复慢探测、大面积 503 却无熔断介入。
        瞬时 502/500 等general 上游错误仍不累计，避免抖动误触发。

        :param auth_failure: 是否为登录态失效（401/403）。
        :param unavailable_failure: 是否为上游不可用（client_not_running）。
        """
        if not self.enabled:
            return
        with self._lock:
            if self.state == "half_open":
                # 半开探测失败 → 重新熔断
                self._open_locked()
                return
            if self.state != "closed":
                return
            if not (auth_failure or unavailable_failure):
                # 非鉴权、非上游不可用的失败不累计（避免 502 抖动误触发）
                return
            self._fail_count += 1
            if self._fail_count >= self.threshold:
                self._open_locked()

    def _open_locked(self) -> None:
        self.state = "open"
        self._opened_at = self._now()
        self._half_allowed = 0
        if self._on_open:
            self._on_open(self._fail_count)

    # -- 状态获取 ----------------------------------------------------------

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "enabled": self.enabled,
                "state": self.state,
                "fail_count": self._fail_count,
                "threshold": self.threshold,
                "opened_at": self._opened_at,
                "cooldown": self.cooldown,
                "half_open_limit": self.half_open_limit,
                "half_allowed": self._half_allowed,
            }

    def quick_fail_error(self) -> CircuitOpenError:
        """构造熔断快速失败错误（供调用方直接抛出）。"""
        return CircuitOpenError(
            "上游已熔断：MobileWork 模型通道连续失败（登录态失效或代理不可达）。"
            "请检查客户端登录状态与模型代理；服务将在冷却后半开探测并自动恢复。"
        )


#: 进程内全局熔断器（由 server 启动时注入配置）
_breaker = AuthCircuitBreaker()


def get_breaker() -> AuthCircuitBreaker:
    return _breaker


def configure_breaker(
    *,
    enabled: bool = True,
    threshold: int = 5,
    cooldown: float = 60.0,
    half_open_limit: int = 1,
    on_open: Callable[[int], None] | None = None,
    on_close: Callable[[], None] | None = None,
) -> AuthCircuitBreaker:
    """用 Settings 配置重建全局熔断器（服务启动时调用一次）。"""
    global _breaker  # noqa: PLW0603
    _breaker = AuthCircuitBreaker(
        enabled=enabled,
        threshold=threshold,
        cooldown=cooldown,
        half_open_limit=half_open_limit,
        on_open=on_open,
        on_close=on_close,
    )
    return _breaker
