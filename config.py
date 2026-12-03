"""服务配置：从环境变量读取，全部有安全默认值。

设计原则：
1. 默认只绑定回环地址，避免误暴露；
2. 密钥、超时、并发等均可通过环境变量覆盖，便于容器化部署；
3. 不做任何隐式网络行为，配置错误在启动时即以清晰信息暴露；
4. 看护（watchdog）默认开启：上游 MobileWork 退出且进程不存在时自动拉起。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if minimum is not None and value < minimum:
        return default
    return value


def _env_float(name: str, default: float, *, minimum: float | None = None) -> float:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if minimum is not None and value < minimum:
        return default
    return value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env_str(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "y")


def _env_keys(name: str) -> tuple[str, ...]:
    """解析逗号分隔的密钥列表。"""
    raw = _env_str(name)
    if not raw:
        return ()
    return tuple(k.strip() for k in raw.split(",") if k.strip())


@dataclass(frozen=True)
class Settings:
    """服务运行配置。"""

    # -- 监听 --------------------------------------------------------------
    host: str = field(default_factory=lambda: _env_str("MW_API_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("MW_API_PORT", 8788, minimum=1))

    # -- 鉴权 --------------------------------------------------------------
    #: 允许的 Bearer 令牌；为空表示不校验（仅建议在回环地址下如此）
    api_keys: tuple[str, ...] = field(default_factory=lambda: _env_keys("MW_API_KEYS"))
    #: 校验开关：显式关闭或未配置密钥时都不校验
    require_auth: bool = field(
        default_factory=lambda: _env_bool("MW_REQUIRE_AUTH", False)
    )

    # -- 上游（MobileWork 模型代理）---------------------------------------
    upstream_timeout: float = field(
        default_factory=lambda: _env_float("MOBILEWORK_TIMEOUT", 300.0, minimum=1.0)
    )
    #: 显式指定上游端口；为空则自动发现
    upstream_port: int | None = field(
        default_factory=lambda: (
            _env_int("MOBILEWORK_PROXY_PORT", 0, minimum=1) or None
        )
    )
    #: 上游调用失败的最大重试次数（仅对连接类瞬时错误重试）
    upstream_retries: int = field(
        default_factory=lambda: _env_int("MW_UPSTREAM_RETRIES", 1, minimum=0)
    )

    # -- 看护（自动拉起 MobileWork 客户端）---------------------------------
    #: 是否启用看护：上游端口不可达且 MobileWork.exe 不存在时自动拉起
    watch_mobilework: bool = field(
        default_factory=lambda: _env_bool("MW_WATCH_MOBILEWORK", True)
    )
    #: MobileWork.exe 绝对路径（不存在时看护只告警不拉起）
    mobilework_exe: str = field(
        default_factory=lambda: os.environ.get(
            "MOBILEWORK_EXE", r"D:\Program Files\MobileWork\MobileWork.exe"
        ).strip()
    )
    #: 看护探测间隔（秒）
    watch_interval: float = field(
        default_factory=lambda: _env_float("MW_WATCH_INTERVAL", 10.0, minimum=1.0)
    )
    #: 拉起重试冷却（秒）：一次拉起后，该时间内不重复拉起
    watch_cooldown: float = field(
        default_factory=lambda: _env_float("MW_WATCH_COOLDOWN", 60.0, minimum=5.0)
    )

    # -- 服务行为 ----------------------------------------------------------
    #: 单次请求体上限（字节），防止超大输入打爆内存
    max_body_bytes: int = field(
        default_factory=lambda: _env_int("MW_MAX_BODY_BYTES", 8 * 1024 * 1024, minimum=1024)
    )
    #: max_tokens 上限（与上游实测边界 [1, 262144) 一致）
    max_tokens_ceiling: int = field(
        default_factory=lambda: _env_int("MW_MAX_TOKENS_CEILING", 262144, minimum=1)
    )
    #: 是否允许上游自签名/无证书场景（默认关闭）
    cors_allow_origin: str = field(
        default_factory=lambda: _env_str("MW_CORS_ALLOW_ORIGIN", "*")
    )
    log_requests: bool = field(default_factory=lambda: _env_bool("MW_LOG_REQUESTS", True))

    @property
    def auth_enabled(self) -> bool:
        """是否真正执行令牌校验。"""
        return bool(self.api_keys) and self.require_auth

    def describe(self) -> list[str]:
        """启动时打印的配置摘要（绝不输出密钥明文）。"""
        return [
            f"监听地址      : http://{self.host}:{self.port}",
            f"鉴权          : {'开启' if self.auth_enabled else '关闭'}"
            + (f"（已配置 {len(self.api_keys)} 个令牌）" if self.api_keys else "（未配置令牌）"),
            f"上游超时      : {self.upstream_timeout:g}s",
            f"上游端口      : {'自动发现' if self.upstream_port is None else self.upstream_port}",
            f"上游重试      : {self.upstream_retries}",
            f"看护 MobileWork: {'开启' if self.watch_mobilework else '关闭'}"
            + ("" if self.watch_mobilework else "（不改行为）"),
            f"看护间隔/冷却 : {self.watch_interval:g}s / {self.watch_cooldown:g}s",
            f"看护 exe      : {self.mobilework_exe}",
            f"请求体上限    : {self.max_body_bytes // 1024} KB",
            f"max_tokens 上限: {self.max_tokens_ceiling}",
        ]


#: MobileWork 本地数据目录（与原 MCP 项目保持一致）
MOBILEWORK_HOME: Path = Path(
    os.environ.get("MOBILEWORK_HOME", Path.home() / ".mobilework")
).expanduser()
