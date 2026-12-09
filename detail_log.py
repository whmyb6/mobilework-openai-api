"""大模型调用详细日志 —— 按月分文件落盘（NDJSON），带大小轮转与截断。

与 GUI 主界面日志分离：
- 主界面日志：一行摘要（POST /v1/chat/completions … (1234ms)）
- 本模块：把每次请求的完整结构化上下文（请求体、消息、响应、
  模型、耗时、错误、usage 等）以 JSON 行追加写入
  ``logs/YYYY-MM.log``（按月分文件，跨月自动切换）。

v1.6.1 增强：
- 大小轮转：单文件超过 ``MAX_FILE_BYTES``（默认 100MB）自动轮转到
  ``YYYY-MM.log.1`` / ``.2`` …（新数据写 .1，旧的依次后移）；
  只保留最近 ``MAX_FILES``（默认 5）个文件，最旧自动删除，
  防止无上限增长撑爆磁盘。
- 大字段截断：超长字段（messages / response.content / error 等文本）
  超过 ``MAX_FIELD_CHARS``（默认 2000）截断并附截断标记，
  避免单条记录巨大拖垮日志。
- 可配置：环境变量 MW_DETAIL_LOG_MAX_MB / MW_DETAIL_LOG_MAX_FILES /
  MW_DETAIL_LOG_MAX_FIELD，或 settings.json 同名字段（白名单）。

设计要点（保留自 v1.5.4）：
- 零第三方依赖，仅用标准库；
- 文件句柄常驻并按需重开：每次写入前检查当前月份与文件大小；
- 追加模式打开（不要覆盖历史记录）；
- 写入失败静默降级（不影响主服务）。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

#: 日志目录名（相对 exe / 项目根目录）
LOGS_DIRNAME = "logs"

#: 详细日志总开关（默认开启；置 False 可整体关闭）
ENABLED = True

#: 单文件大小上限（字节，默认 100MB）
MAX_FILE_BYTES = 100 * 1024 * 1024
#: 单个月份文件轮转后保留的最大文件数（默认 5：.log 之外最多 4 个轮转）
MAX_FILES = 5
#: 字段内容截断上限（字符，超长字段截断并标记）
MAX_FIELD_CHARS = 2000
#: 被截断字段的最大个数（防止极端大量超长字段时标记本身膨胀）
MAX_TRUNCATED_FIELDS = 8

#: 截断后附加的标记后缀
_TRUNC_MARK = "…[truncated]"

_lock = threading.Lock()
_fh: Any = None        # 当前打开的文件句柄
_fh_key = ""           # 当前句柄对应的月份键（YYYY-MM）
_fh_dir: Path | None = None   # 当前打开的目录（防止跨目录串扰）
_fh_seq = 0            # 当前句柄对应的轮转序号（0 = 主文件）

#: 从环境变量读取配置（测试可在写入前调用 _reload_config() 覆盖）
CONFIG_KEYS = ("MW_DETAIL_LOG_MAX_MB", "MW_DETAIL_LOG_MAX_FILES",
               "MW_DETAIL_LOG_MAX_FIELD")


def _reload_config() -> None:
    """从环境变量刷新轮转/截断配置（跨文件可用、可测试覆盖）。"""
    global MAX_FILE_BYTES, MAX_FILES, MAX_FIELD_CHARS  # noqa: PLW0603
    _mb = os.environ.get("MW_DETAIL_LOG_MAX_MB")
    if _mb:
        try:
            MAX_FILE_BYTES = max(1, int(float(_mb) * 1024 * 1024))
        except (TypeError, ValueError):
            pass
    _nf = os.environ.get("MW_DETAIL_LOG_MAX_FILES")
    if _nf:
        try:
            MAX_FILES = max(1, int(_nf))
        except (TypeError, ValueError):
            pass
    _fc = os.environ.get("MW_DETAIL_LOG_MAX_FIELD")
    if _fc:
        try:
            MAX_FIELD_CHARS = max(100, int(_fc))
        except (TypeError, ValueError):
            pass


_reload_config()


def configure(*, max_mb: float | None = None, max_files: int | None = None,
              max_field: int | None = None) -> None:
    """用 Settings 中的配置覆盖模块阈值（服务启动时调用）。

    参数均可选；传入 None 表示保留当前值（此前已由环境变量/_reload_config 设置）。
    数值非法时静默忽略，避免配置文件写错导致服务启动失败。
    调用后关闭当前句柄，下一次写入会按新阈值重新检查轮转/截断。
    """
    global MAX_FILE_BYTES, MAX_FILES, MAX_FIELD_CHARS  # noqa: PLW0603
    if max_mb is not None:
        try:
            _mb = float(max_mb)
            if _mb > 0:
                MAX_FILE_BYTES = max(1, int(_mb * 1024 * 1024))
        except (TypeError, ValueError):
            pass
    if max_files is not None:
        try:
            _nf = int(max_files)
            if _nf >= 1:
                MAX_FILES = _nf
        except (TypeError, ValueError):
            pass
    if max_field is not None:
        try:
            _fc = int(max_field)
            if _fc >= 100:
                MAX_FIELD_CHARS = _fc
        except (TypeError, ValueError):
            pass
    close()


def _log_dir() -> Path:
    """日志目录：exe 打包时为 exe 所在目录/logs，源码运行为项目目录/logs。"""
    if getattr(sys, "frozen", False):  # type: ignore[attr-defined]
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    return base / LOGS_DIRNAME


def _current_key() -> str:
    """当前月份键，如 2026-12。"""
    return datetime.now().strftime("%Y-%m")


def _truncate_value(value: Any, key: str) -> tuple[Any, bool]:
    """把超长字符串/大容器截断；返回 (处理后的值, 是否被截断)。"""
    if isinstance(value, str):
        if len(value) > MAX_FIELD_CHARS:
            return value[:MAX_FIELD_CHARS] + _TRUNC_MARK, True
        return value, False
    if isinstance(value, list):
        truncated = False
        # 先整体估长：JSON 序列化超过上限则直接裁掉尾部元素
        rough = 0
        out: list[Any] = []
        for item in value:
            rough += len(json.dumps(item, ensure_ascii=False, default=str)) + 2
            if rough > MAX_FIELD_CHARS:
                out.append(_TRUNC_MARK)
                truncated = True
                break
            out.append(_truncate_value(item, key)[0])
        return out, truncated
    if isinstance(value, dict):
        out = {}
        truncated = False
        for k, v in value.items():
            vv, t = _truncate_value(v, k)
            out[k] = vv
            truncated = truncated or t
        return out, truncated
    return value, False


def _truncate_record(record: dict[str, Any]) -> dict[str, Any]:
    """对记录中的超长字段做截断（顶层字段逐一处理，最多标记 N 个）。"""
    out: dict[str, Any] = {}
    marked = 0
    for k, v in record.items():
        if marked >= MAX_TRUNCATED_FIELDS:
            # 达到标记上限：记录本身追加整体标记，其余字段原样（可能仍长但已兜底）
            out[k] = v
            continue
        vv, t = _truncate_value(v, k)
        out[k] = vv
        if t:
            marked += 1
    return out


def _rotate_if_needed(path: Path, key: str) -> None:
    """当前主文件超限时执行轮转：.log -> .1 -> .2 … 并清理最旧。"""
    try:
        if path.exists() and path.stat().st_size > MAX_FILE_BYTES:
            # 后移现有轮转文件：先删最旧，再依次后移
            max_seq = MAX_FILES - 1  # 主文件之外最多 MAX_FILES-1 个
            oldest = path.with_name(f"{key}.log.{max_seq}")
            last_existing = None
            # 找出当前实际存在的最大序号，从大往小后移
            existing = [p for p in path.parent.glob(f"{key}.log.[0-9]*")]
            # 解析序号，降序处理
            seqs = []
            for p in existing:
                m = re.search(r"\.log\.(\d+)$", p.name)
                if m:
                    seqs.append((int(m.group(1)), p))
            for seq, p in sorted(seqs, key=lambda t: t[0], reverse=True):
                if seq + 1 < MAX_FILES:
                    p.replace(path.with_name(f"{key}.log.{seq + 1}"))
                else:
                    # 达到保留上限：删除最旧
                    try:
                        p.unlink()
                    except OSError:
                        pass
            path.replace(path.with_name(f"{key}.log.1"))
    except OSError:
        pass


def _ensure_file(key: str, directory: Path) -> Any:
    """确保打开 key 对应月份的文件句柄；月份变化/轮转时切换。"""
    global _fh, _fh_key, _fh_dir, _fh_seq  # noqa: PLW0603
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{key}.log"
    # 轮转检查：写前判断主文件是否超限
    if _fh is None or _fh_key != key or _fh_dir != directory:
        # 切换到（新）月份：先关旧句柄
        if _fh is not None:
            try:
                _fh.close()
            except Exception:  # noqa: BLE001
                pass
            _fh = None
        _rotate_if_needed(path, key)
        try:
            fh = open(path, "a", encoding="utf-8", buffering=1)  # 追加，行缓冲
            _fh, _fh_key, _fh_dir, _fh_seq = fh, key, directory, 0
            return fh
        except OSError:
            return None
    # 句柄有效但文件增长超限 → 关句柄、轮转、重开
    if path.stat().st_size > MAX_FILE_BYTES:
        try:
            _fh.close()
        except Exception:  # noqa: BLE001
            pass
        _fh = None
        _rotate_if_needed(path, key)
        try:
            fh = open(path, "a", encoding="utf-8", buffering=1)
            _fh, _fh_key, _fh_dir, _fh_seq = fh, key, directory, 0
            return fh
        except OSError:
            return None
    return _fh


def write_detail(record: dict[str, Any]) -> None:
    """把一条详细日志以 JSON 行写入当月文件（自动轮转+截断）。

    record 为任意可 JSON 序列化的字典；自动补充写入时间戳。
    失败时静默忽略（不影响业务）。
    """
    if not ENABLED:
        return
    try:
        line = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            **record,
        }
        line = _truncate_record(line)
        with _lock:
            fh = _ensure_file(_current_key(), _log_dir())
            if fh is None:
                return
            fh.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001
        pass


def close() -> None:
    """关闭当前文件句柄（退出时调用）。"""
    global _fh, _fh_key, _fh_dir, _fh_seq  # noqa: PLW0603
    with _lock:
        if _fh is not None:
            try:
                _fh.close()
            except Exception:  # noqa: BLE001
                pass
            _fh = None
        _fh_key = ""
        _fh_dir = None
        _fh_seq = 0
