"""配置文件（settings.json）机制回归测试。

覆盖：
- 默认值读取；
- 写入 → 重新读取（优先级：文件）；
- 环境变量覆盖文件；
- 非白名单键被过滤；
- 损坏文件优雅降级为默认。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402

PASS = 0


def _ok(msg: str) -> None:
    global PASS
    PASS += 1
    print(f"[PASS] {msg}")


def _with_temp_config():
    """把配置文件临时改到独立目录，测试后恢复。"""
    tmpdir = Path(tempfile.mkdtemp(prefix="mwcfg_"))
    orig_dir = config.config_dir
    config.config_dir = lambda: tmpdir  # type: ignore[assignment]
    config.invalidate_config_cache()
    return tmpdir, orig_dir


def _restore(orig_dir):
    config.config_dir = orig_dir  # type: ignore[assignment]
    config.invalidate_config_cache()


def test_defaults() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        s = config.Settings()
        assert s.mobilework_exe == config._cfg_str(
            "MOBILEWORK_EXE", "mobilework_exe",
            r"D:\Program Files\MobileWork\MobileWork.exe"), s.mobilework_exe
        assert s.watch_mobilework is True
        assert s.watch_interval == 10.0
        assert s.watch_cooldown == 60.0
        _ok("默认值：无配置文件时取内置默认")
    finally:
        _restore(orig)


def test_write_then_read() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        p = config.save_config_file({
            "mobilework_exe": "D:/Custom/MobileWork.exe",
            "watch_mobilework": False,
            "watch_interval": 20,
            "watch_cooldown": 90,
        })
        assert p.exists(), "配置文件未生成"
        assert config.config_path() == p
        s = config.Settings()
        assert s.mobilework_exe == "D:/Custom/MobileWork.exe", s.mobilework_exe
        assert s.watch_mobilework is False
        assert s.watch_interval == 20.0
        assert s.watch_cooldown == 90.0
        _ok("写入 → 重新读取：文件值生效")
    finally:
        _restore(orig)


def test_env_overrides_file() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        config.save_config_file({"mobilework_exe": "D:/File/From/Config.exe"})
        os.environ["MOBILEWORK_EXE"] = "E:/From/Env.exe"
        config.invalidate_config_cache()
        s = config.Settings()
        assert s.mobilework_exe == "E:/From/Env.exe", s.mobilework_exe
        _ok("优先级：环境变量覆盖配置文件")
    finally:
        os.environ.pop("MOBILEWORK_EXE", None)
        config.invalidate_config_cache()
        _restore(orig)


def test_nonwhitelist_filtered() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        config.save_config_file({"mobilework_exe": "D:/x.exe", "hack": "1", "port": 9999})
        import json
        data = json.loads(config.config_path().read_text(encoding="utf-8"))
        assert "hack" not in data, data
        assert "port" not in data, data
        assert data.get("mobilework_exe") == "D:/x.exe"
        _ok("白名单：非持久化键被过滤")
    finally:
        _restore(orig)


def test_corrupt_file_fallback() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        config.config_path().write_text("{ this is not json", encoding="utf-8")
        config.invalidate_config_cache()
        s = config.Settings()
        assert s.mobilework_exe.endswith("MobileWork.exe")
        _ok("容错：损坏配置文件回退默认（不抛异常）")
    finally:
        _restore(orig)


def test_merge_keeps_existing() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        config.save_config_file({"mobilework_exe": "D:/a.exe", "watch_interval": 30})
        config.save_config_file({"watch_cooldown": 120})
        import json
        data = json.loads(config.config_path().read_text(encoding="utf-8"))
        assert data["mobilework_exe"] == "D:/a.exe", data
        assert data["watch_interval"] == 30, data
        assert data["watch_cooldown"] == 120, data
        _ok("合并写入：保留既有键")
    finally:
        _restore(orig)


if __name__ == "__main__":
    test_defaults()
    test_write_then_read()
    test_env_overrides_file()
    test_nonwhitelist_filtered()
    test_corrupt_file_fallback()
    test_merge_keeps_existing()
    print(f"\n全部通过：{PASS} 项")
