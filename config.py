"""服务配置：环境变量 > 配置文件(settings.json) > 内置默认值。

设计原则：
1. 默认只绑定回环地址，避免误暴露；
2. 密钥、超时、并发等均可通过环境变量覆盖，便于容器化部署；
3. 不做任何隐式网络行为，配置错误在启动时即以清晰信息暴露；
4. 看护（watchdog）默认开启：上游 MobileWork 退出且进程不存在时自动拉起；
5. GUI「设置」写入的可持久化项存于 settings.json（见 load_config_file /
   save_config_file），环境变量优先级最高，可临时覆盖文件设置。

读取优先级（高 → 低）：环境变量 > settings.json > 内置默认值。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

#: 配置文件文件名（与 config.py / exe 同目录）
CONFIG_FILENAME = "settings.json"

#: 允许写入配置文件的键（防止误写入非持久化字段）
PERSISTENT_KEYS: tuple[str, ...] = (
    "host",
    "mobilework_exe",
    "watch_mobilework",
    "watch_interval",
    "watch_cooldown",
    "upstream_port",
    "upstream_mode",
    "host_port",
    "host_admin_port",
    "host_data_dir",
    "host_exe",
    "upstream_timeout",
    "upstream_retries",
    "watch_restart_on_hung",
    "watch_auth_check",
    "watch_oidc_base",
    "watch_max_restarts",
    "detail_log_max_mb",
    "detail_log_max_files",
    "detail_log_max_field",
    "circuit_breaker_enabled",
    "circuit_breaker_threshold",
    "circuit_breaker_cooldown",
    "circuit_breaker_half_open_limit",
)


def config_dir() -> Path:
    """配置文件所在目录。

    - 打包为 exe 时：exe 所在目录（用户可见、可编辑）；
    - 源码运行时：本模块（项目）目录。
    """
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    return base


def config_path() -> Path:
    """settings.json 的完整路径。"""
    return config_dir() / CONFIG_FILENAME


def _load_config_file() -> dict:
    """读取 settings.json；不存在或损坏时返回空字典（不抛异常）。"""
    path = config_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


#: 进程内配置缓存（避免每次构造 Settings 都读磁盘）
_FILE_CACHE: dict | None = None
_FILE_CACHE_MTIME: float = -1.0


def _file_config() -> dict:
    """带 mtime 失效的配置文件缓存。"""
    global _FILE_CACHE, _FILE_CACHE_MTIME  # noqa: PLW0603
    path = config_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        _FILE_CACHE, _FILE_CACHE_MTIME = {}, -1.0
        return {}
    if _FILE_CACHE is None or mtime != _FILE_CACHE_MTIME:
        _FILE_CACHE = _load_config_file()
        _FILE_CACHE_MTIME = mtime
    return _FILE_CACHE


def invalidate_config_cache() -> None:
    """写入配置后调用，强制下次重新读取。"""
    global _FILE_CACHE, _FILE_CACHE_MTIME  # noqa: PLW0603
    _FILE_CACHE, _FILE_CACHE_MTIME = None, -1.0


def save_config_file(updates: dict) -> Path:
    """把 updates 合并写入 settings.json，返回写入路径。

    仅写入 PERSISTENT_KEYS 中的键；其余键被忽略。已存在的其它键保留。
    """
    path = config_path()
    current = _load_config_file()
    for key, value in updates.items():
        if key in PERSISTENT_KEYS:
            current[key] = value
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)  # 原子替换，避免写一半损坏
    invalidate_config_cache()
    return path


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


# ---------------------------------------------------------------------------
# 取值：环境变量 > 配置文件 > 默认值
# ---------------------------------------------------------------------------


def _cfg_str(env_name: str, cfg_key: str, default: str = "") -> str:
    env = _env_str(env_name)
    if env:
        return env
    val = _file_config().get(cfg_key)
    if isinstance(val, str) and val.strip():
        return val.strip()
    return default


#: 自建宿主 dist 目录（默认宿主 exe 在此目录内按版本号择优）
HOST_DIST_DIR = r"D:\MobileWork\mw-proxy-host\dist"


def _host_exe_version_key(name: str) -> tuple:
    """按版本号自然序比较宿主 exe 文件名：MWProxyHost_v0.3.10 > v0.3.6 > v0.3.2。"""
    import re

    m = re.search(r"_v?(\d+(?:\.\d+)*)", name, re.IGNORECASE)
    nums = tuple(int(x) for x in m.group(1).split(".")) if m else ()
    return nums


def resolve_host_exe() -> str:
    """解析自建宿主 exe 路径（v1.7.2：默认不再写死带版本号的 v0.3.2）。

    优先级：环境变量 MW_HOST_EXE > settings.json 的 host_exe > 自动解析：
    在 ``HOST_DIST_DIR`` 下挑选版本号最高的 ``MWProxyHost_v*.exe``；
    目录不存在/无匹配时回落到 ``MWProxyHost.exe``（无版本号通用名）或 ``v0.3.2``。
    """
    env = _env_str("MW_HOST_EXE")
    if env:
        return env
    val = _file_config().get("host_exe")
    if isinstance(val, str) and val.strip():
        return val.strip()
    try:
        from pathlib import Path

        dist = Path(HOST_DIST_DIR)
        if dist.is_dir():
            cands = [p for p in dist.glob("MWProxyHost_v*.exe") if p.is_file()]
            if cands:
                best = max(cands, key=lambda p: (_host_exe_version_key(p.name), p.name))
                return str(best)
    except OSError:
        pass
    return os.path.join(HOST_DIST_DIR, "MWProxyHost.exe")


def _cfg_int(env_name: str, cfg_key: str, default: int, *,
             minimum: int | None = None) -> int:
    raw = _env_str(env_name)
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return default
    else:
        val = _file_config().get(cfg_key)
        if isinstance(val, bool) or not isinstance(val, (int, float, str)):
            return default
        try:
            value = int(val)
        except (ValueError, TypeError):
            return default
    if minimum is not None and value < minimum:
        return default
    return value


def _cfg_float(env_name: str, cfg_key: str, default: float, *,
               minimum: float | None = None) -> float:
    raw = _env_str(env_name)
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return default
    else:
        val = _file_config().get(cfg_key)
        if isinstance(val, bool) or not isinstance(val, (int, float, str)):
            return default
        try:
            value = float(val)
        except (ValueError, TypeError):
            return default
    if minimum is not None and value < minimum:
        return default
    return value


def _cfg_bool(env_name: str, cfg_key: str, default: bool = False) -> bool:
    raw = _env_str(env_name).lower()
    if raw:
        return raw in ("1", "true", "yes", "on", "y")
    val = _file_config().get(cfg_key)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on", "y")
    return default


@dataclass(frozen=True)
class Settings:
    """服务运行配置。"""

    # -- 监听 --------------------------------------------------------------
    #: 监听地址：环境变量 MW_API_HOST > settings.json 的 host > 默认 127.0.0.1。
    #: 设为 0.0.0.0 可监听所有网卡，局域网内其他机器可访问。
    host: str = field(default_factory=lambda: _cfg_str(
        "MW_API_HOST", "host", "127.0.0.1"))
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
        default_factory=lambda: _cfg_float(
            "MOBILEWORK_TIMEOUT", "upstream_timeout", 300.0, minimum=1.0)
    )
    #: 显式指定上游端口；为空则自动发现
    upstream_port: int | None = field(
        default_factory=lambda: (
            _cfg_int("MOBILEWORK_PROXY_PORT", "upstream_port", 0, minimum=1) or None
        )
    )
    # -- 上游来源（原生 MobileWork / 自建 MWProxyHost）--------------------
    #: 上游来源：
    #:   "native" = 原生 MobileWork 客户端（7820 端口文件自动发现，默认，行为不变）
    #:   "host"   = 自建 MWProxyHost_v0.3.2 模型签名代理宿主（独立登录态）
    #: 环境变量 MW_UPSTREAM_MODE 优先于 settings.json 的 upstream_mode。
    upstream_mode: str = field(
        default_factory=lambda: (
            _cfg_str("MW_UPSTREAM_MODE", "upstream_mode", "native").strip().lower()
            or "native"
        )
    )
    #: 自建宿主代理端口（MWProxyHost_v0.3.2 默认 7821）
    host_port: int = field(
        default_factory=lambda: _cfg_int("MW_HOST_PORT", "host_port", 7821, minimum=1)
    )
    #: 自建宿主控制面端口（/status 探活，默认 3031）
    host_admin_port: int = field(
        default_factory=lambda: _cfg_int(
            "MW_HOST_ADMIN_PORT", "host_admin_port", 3031, minimum=1)
    )
    #: 自建宿主数据目录（端口文件 <dataDir>/model-proxy-port，默认 ~/.mobilework-host）
    host_data_dir: str = field(
        default_factory=lambda: (
            _cfg_str("MW_HOST_DATA_DIR", "host_data_dir", "~/.mobilework-host")
        )
    )
    #: 自建宿主可执行文件（v1.7.2：默认自动解析 dist 下最新 MWProxyHost_v*.exe，不写死版本号）
    host_exe: str = field(default_factory=resolve_host_exe)
    #: 上游调用失败的最大重试次数（仅对连接类瞬时错误重试）
    upstream_retries: int = field(
        default_factory=lambda: _cfg_int(
            "MW_UPSTREAM_RETRIES", "upstream_retries", 1, minimum=0)
    )

    # -- 看护（自动拉起 MobileWork 客户端）---------------------------------
    #: 是否启用看护：上游端口不可达且 MobileWork.exe 不存在时自动拉起
    watch_mobilework: bool = field(
        default_factory=lambda: _cfg_bool("MW_WATCH_MOBILEWORK", "watch_mobilework", True)
    )
    #: MobileWork.exe 绝对路径（不存在时看护只告警不拉起）
    mobilework_exe: str = field(
        default_factory=lambda: _cfg_str(
            "MOBILEWORK_EXE", "mobilework_exe",
            r"D:\Program Files\MobileWork\MobileWork.exe",
        )
    )
    #: 看护探测间隔（秒）
    watch_interval: float = field(
        default_factory=lambda: _cfg_float(
            "MW_WATCH_INTERVAL", "watch_interval", 10.0, minimum=1.0)
    )
    #: 拉起重试冷却（秒）：一次拉起后，该时间内不重复拉起
    watch_cooldown: float = field(
        default_factory=lambda: _cfg_float(
            "MW_WATCH_COOLDOWN", "watch_cooldown", 60.0, minimum=5.0)
    )
    #: 进程存在但卡死/会话失效时自动重启（v1.6.0；参考 mobilework-relogin）
    #: 关闭时仅保留"进程不存在则拉起"的旧行为
    watch_restart_on_hung: bool = field(
        default_factory=lambda: _cfg_bool(
            "MW_WATCH_RESTART_ON_HUNG", "watch_restart_on_hung", True)
    )
    #: 启用登录态心跳校验（OIDC gm/client/ping；端口通但 unauthed 视为失效）
    watch_auth_check: bool = field(
        default_factory=lambda: _cfg_bool(
            "MW_WATCH_AUTH_CHECK", "watch_auth_check", True)
    )
    #: OIDC 心跳端点显式覆盖（默认自动发现 .env.demo.local）；留空 = 自动
    watch_oidc_base: str = field(
        default_factory=lambda: _cfg_str(
            "MW_WATCH_OIDC_BASE", "watch_oidc_base", "")
    )
    #: 连续重启轮次上限（防死循环弹进程；0 = 不限制）
    watch_max_restarts: int = field(
        default_factory=lambda: _cfg_int(
            "MW_WATCH_MAX_RESTARTS", "watch_max_restarts", 3, minimum=0)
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
    #: 详细日志单文件上限（MB）：环境变量 MW_DETAIL_LOG_MAX_MB > settings.json
    detail_log_max_mb: float = field(
        default_factory=lambda: _cfg_float(
            "MW_DETAIL_LOG_MAX_MB", "detail_log_max_mb", 100.0, minimum=0.01)
    )
    #: 详细日志每个月份保留的文件总数（含主文件）：默认 5
    detail_log_max_files: int = field(
        default_factory=lambda: _cfg_int(
            "MW_DETAIL_LOG_MAX_FILES", "detail_log_max_files", 5, minimum=1)
    )
    #: 详细日志单字段截断长度（字符）：默认 2000
    detail_log_max_field: int = field(
        default_factory=lambda: _cfg_int(
            "MW_DETAIL_LOG_MAX_FIELD", "detail_log_max_field", 2000, minimum=100)
    )

    # -- 上游 401 熔断（v1.6.3）-------------------------------------------
    #: 是否启用上游鉴权失败熔断：连续出现登录态失效(401/403)时暂停调用上游
    circuit_breaker_enabled: bool = field(
        default_factory=lambda: _cfg_bool(
            "MW_CIRCUIT_BREAKER_ENABLED", "circuit_breaker_enabled", True)
    )
    #: 触发熔断的连续 401 阈值（默认 5 次）
    circuit_breaker_threshold: int = field(
        default_factory=lambda: _cfg_int(
            "MW_CIRCUIT_BREAKER_THRESHOLD", "circuit_breaker_threshold", 5, minimum=2)
    )
    #: 熔断冷却时间（秒）：熔断后此期间内快速失败，不调用上游
    circuit_breaker_cooldown: float = field(
        default_factory=lambda: _cfg_float(
            "MW_CIRCUIT_BREAKER_COOLDOWN", "circuit_breaker_cooldown", 60.0, minimum=1.0)
    )
    #: 半开探测允许的请求数（默认 1：熔断冷却结束后放行一个请求探测上游）
    circuit_breaker_half_open_limit: int = field(
        default_factory=lambda: _cfg_int(
            "MW_CIRCUIT_BREAKER_HALF_OPEN_LIMIT", "circuit_breaker_half_open_limit",
            1, minimum=1)
    )
    #: 是否允许上游自签名/无证书场景（默认关闭）
    cors_allow_origin: str = field(
        default_factory=lambda: _env_str("MW_CORS_ALLOW_ORIGIN", "*")
    )
    log_requests: bool = field(default_factory=lambda: _env_bool("MW_LOG_REQUESTS", True))

    @property
    def is_host_mode(self) -> bool:
        """当前上游来源是否为自建 MWProxyHost（upstream_mode=host）。"""
        return self.upstream_mode.strip().lower() == "host"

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
            f"上游来源      : "
            + ("自建 MWProxyHost（独立登录态）"
               + f" 端口 {self.host_port} / 控制面 {self.host_admin_port} / 数据目录 {self.host_data_dir}"
               if self.is_host_mode else
               "原生 MobileWork 客户端（端口文件自动发现）"),
            f"上游超时      : {self.upstream_timeout:g}s",
            f"上游端口      : " + (
                str(self.host_port) if self.is_host_mode else
                ('自动发现' if self.upstream_port is None else str(self.upstream_port))),
            f"上游重试      : {self.upstream_retries}",
            f"看护 MobileWork: {'开启' if self.watch_mobilework else '关闭'}"
            + ("" if self.watch_mobilework else "（不改行为）"),
            f"看护间隔/冷却 : {self.watch_interval:g}s / {self.watch_cooldown:g}s",
            f"看护 exe      : "
            + (self.host_exe if self.is_host_mode else self.mobilework_exe)
            + ("（自建宿主）" if self.is_host_mode else "（原生客户端）"),
            f"配置文件      : {config_path()}"
            + ("" if config_path().exists() else "（尚未创建，可在界面「设置」中保存）"),
            f"请求体上限    : {self.max_body_bytes // 1024} KB",
            f"max_tokens 上限: {self.max_tokens_ceiling}",
            f"详细日志轮转  : {self.detail_log_max_mb:g}MB × "
            f"{self.detail_log_max_files} 个 / 字段 {self.detail_log_max_field} 字符",
            f"上游熔断      : {'开启' if self.circuit_breaker_enabled else '关闭'}"
            + (f"（阈值 {self.circuit_breaker_threshold} 次 / 冷却 "
               f"{self.circuit_breaker_cooldown:g}s；覆盖 401 与代理不可达）"
               if self.circuit_breaker_enabled else ""),
        ]


#: MobileWork 本地数据目录（与原 MCP 项目保持一致）
MOBILEWORK_HOME: Path = Path(
    os.environ.get("MOBILEWORK_HOME", Path.home() / ".mobilework")
).expanduser()
