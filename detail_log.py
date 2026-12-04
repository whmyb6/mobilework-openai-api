"""大模型调用详细日志 —— 按月分文件落盘（NDJSON）。

与 GUI 主界面日志分离：
- 主界面日志：一行摘要（POST /v1/chat/completions … (1234ms)）
- 本模块：把每次请求的完整结构化上下文（请求体、消息、响应、
  模型、耗时、错误、usage 等）以 JSON 行追加写入
  ``logs/YYYY-MM.log``（按月分文件，跨月自动切换）。

设计要点：
- 零第三方依赖，仅用标准库；
- 文件句柄常驻并按需重开：每次写入前检查当前月份，
  与打开文件所属月份不一致时自动切换到新文件；
- 追加模式打开（不要覆盖历史记录）；
- 写入失败静默降级（不影响主服务）。
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

#: 日志目录名（相对 exe / 项目根目录）
LOGS_DIRNAME = "logs"

#: 详细日志总开关（默认开启；置 False 可整体关闭）
ENABLED = True

_lock = threading.Lock()
_fh: Any = None        # 当前打开的文件句柄
_fh_key = ""           # 当前句柄对应的月份键（YYYY-MM）
_fh_dir: Path | None = None   # 当前打开的目录（防止跨目录串扰）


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


def _ensure_file(key: str, directory: Path) -> Any:
    """确保打开 key 对应月份的文件句柄；月份变化时切换。"""
    global _fh, _fh_key, _fh_dir  # noqa: PLW0603
    if _fh is not None and _fh_key == key and _fh_dir == directory:
        return _fh
    # 需要切换 / 首次打开：先关旧句柄
    if _fh is not None:
        try:
            _fh.close()
        except Exception:  # noqa: BLE001
            pass
        _fh = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{key}.log"
        fh = open(path, "a", encoding="utf-8", buffering=1)  # 追加，行缓冲
        _fh, _fh_key, _fh_dir = fh, key, directory
        return fh
    except OSError:
        return None


def write_detail(record: dict[str, Any]) -> None:
    """把一条详细日志以 JSON 行写入当月文件。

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
        with _lock:
            fh = _ensure_file(_current_key(), _log_dir())
            if fh is None:
                return
            fh.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001
        pass


def close() -> None:
    """关闭当前文件句柄（退出时调用）。"""
    global _fh, _fh_key, _fh_dir  # noqa: PLW0603
    with _lock:
        if _fh is not None:
            try:
                _fh.close()
            except Exception:  # noqa: BLE001
                pass
            _fh = None
        _fh_key = ""
        _fh_dir = None
