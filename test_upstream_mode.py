"""上游来源设置（v1.7.0）回归测试。

覆盖：
- 默认值：upstream_mode=native，宿主默认端口 7821 / 控制面 3031 / 数据目录 ~/.mobilework-host；
- 持久化：save_config_file 写入 upstream_mode/host_port/host_admin_port/host_data_dir 并可读回；
- 环境变量覆盖：MW_UPSTREAM_MODE / MW_HOST_PORT / MW_HOST_ADMIN_PORT / MW_HOST_DATA_DIR；
- mw_upstream.set_upstream_mode：
  * native → PORT_FILE/PROVIDERS_FILE 指向 ~/.mobilework，FALLBACK_PORTS=(7820,7821,7822,7823)；
  * host   → 指向宿主数据目录，FALLBACK_PORTS=(host_port,)；
  * 非法的 mode 回退 native；
- server.build_settings：把 upstream_mode/host_* 传入 Settings 并把模式同步到 mw_upstream；
- server.build_upstream_watcher：native 模式看护开/端口 7820..7823；
  host 模式（v1.7.1）看护开、目标改为 host_exe、端口仅 host_port，并带拉起参数
  （--autostart --admin-port <adm> --data-dir <dir>）与控制面端口/数据目录/窗口关键字；
- server.apply_upstream_config 幂等。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402
import mw_upstream as up  # noqa: E402
import server as srv  # noqa: E402

PASS = 0


def _ok(msg: str) -> None:
    global PASS
    PASS += 1
    print(f"[PASS] {msg}")


def _with_temp_config():
    tmpdir = Path(tempfile.mkdtemp(prefix="mwcfg_up_"))
    orig = config.config_dir
    config.config_dir = lambda: tmpdir  # type: ignore[assignment]
    config.invalidate_config_cache()
    return tmpdir, orig


def _restore(orig):
    config.config_dir = orig  # type: ignore[assignment]
    config.invalidate_config_cache()


def _reset_upstream():
    up.set_upstream_mode("native", host_port=7821, host_admin_port=3031,
                         host_data_dir="~/.mobilework-host")


def test_defaults() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        s = config.Settings()
        assert s.upstream_mode == "native", s.upstream_mode
        assert s.is_host_mode is False
        assert s.host_port == 7821
        assert s.host_admin_port == 3031
        assert s.host_data_dir == "~/.mobilework-host"
        assert "MWProxyHost" in s.host_exe, s.host_exe
        # v1.7.2：默认值不再写死版本号，自动解析 dist 下版本号最高的 MWProxyHost_v*.exe
        import os as _os
        dist_dir = r"D:\MobileWork\mw-proxy-host\dist"
        if _os.path.isdir(dist_dir):
            cands = [p for p in _os.listdir(dist_dir)
                     if p.lower().startswith("mwproxyhost_v") and p.lower().endswith(".exe")]
            if cands:
                assert _os.path.basename(s.host_exe) == max(
                    cands, key=config._host_exe_version_key), (s.host_exe, cands)
        _ok("默认值：native / 7821 / 3031 / ~/.mobilework-host / host_exe")
    finally:
        _restore(orig)


def test_persist_and_read() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        config.save_config_file({
            "upstream_mode": "host",
            "host_port": 7822,
            "host_admin_port": 3032,
            "host_data_dir": "D:/host-data",
        })
        s = config.Settings()
        assert s.upstream_mode == "host", s.upstream_mode
        assert s.is_host_mode is True
        assert s.host_port == 7822
        assert s.host_admin_port == 3032
        assert s.host_data_dir == "D:/host-data"
        desc = "\n".join(s.describe())
        assert "自建 MWProxyHost" in desc and "D:/host-data" in desc, desc
        _ok("持久化：写入 settings.json 并读回（host 模式）")
    finally:
        _restore(orig)


def test_env_overrides() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        config.save_config_file({"upstream_mode": "native", "host_port": 7821})
        os.environ["MW_UPSTREAM_MODE"] = "host"
        os.environ["MW_HOST_PORT"] = "7900"
        os.environ["MW_HOST_ADMIN_PORT"] = "3099"
        os.environ["MW_HOST_DATA_DIR"] = "E:/env-host"
        config.invalidate_config_cache()
        s = config.Settings()
        assert s.upstream_mode == "host", s.upstream_mode
        assert s.host_port == 7900
        assert s.host_admin_port == 3099
        assert s.host_data_dir == "E:/env-host"
        _ok("优先级：环境变量覆盖配置文件")
    finally:
        for k in ("MW_UPSTREAM_MODE", "MW_HOST_PORT", "MW_HOST_ADMIN_PORT", "MW_HOST_DATA_DIR"):
            os.environ.pop(k, None)
        _restore(orig)


def test_set_upstream_mode_paths() -> None:
    _reset_upstream()
    try:
        t = up.current_upstream_target()
        assert t["mode"] == "native"
        assert ".mobilework" in t["port_file"] and ".mobilework-host" not in t["port_file"], t
        assert up.FALLBACK_PORTS == (7820, 7821, 7822, 7823), up.FALLBACK_PORTS

        t2 = up.set_upstream_mode("host", host_port=7822, host_admin_port=3033,
                                  host_data_dir="D:/mw-host")
        assert t2["mode"] == "host" and t2["host_port"] == 7822
        assert up.PORT_FILE == Path("D:/mw-host/model-proxy-port"), up.PORT_FILE
        assert up.PROVIDERS_FILE == Path("D:/mw-host/config/providers.jsonc"), up.PROVIDERS_FILE
        assert up.OFFICIAL_PROVIDERS_FILE == Path("D:/mw-host/official-providers.json")
        assert up.FALLBACK_PORTS == (7822,), up.FALLBACK_PORTS
        assert t2["admin_url"] == "http://127.0.0.1:3033"

        # 非法模式回退 native
        t3 = up.set_upstream_mode("bogus")
        assert t3["mode"] == "native"
        assert up.FALLBACK_PORTS == (7820, 7821, 7822, 7823)
        _ok("set_upstream_mode：native/host 路径与候选端口切换正确")
    finally:
        _reset_upstream()


def _args():
    return argparse.Namespace(host=None, port=None, self_test=False,
                              require_auth=False, no_cors=False, gui=False, logfile=None)


def test_build_settings_and_watcher() -> None:
    tmpdir, orig = _with_temp_config()
    try:
        _reset_upstream()
        s_native = srv.build_settings(_args())
        assert s_native.upstream_mode == "native"
        kw = srv.build_upstream_watcher(s_native)
        assert kw["watch"] is True
        assert kw["ports"] == (7820, 7821, 7822, 7823), kw
        assert up.current_upstream_mode() == "native"

        config.save_config_file({"upstream_mode": "host", "host_port": 7825,
                                 "host_admin_port": 3035, "host_data_dir": "D:/mw-h"})
        config.invalidate_config_cache()
        s_host = srv.build_settings(_args())
        assert s_host.is_host_mode is True
        assert up.current_upstream_mode() == "host"
        assert up.PORT_FILE == Path("D:/mw-h/model-proxy-port")
        kw2 = srv.build_upstream_watcher(s_host)
        # v1.7.1：host 模式也启用看护，目标改为自建宿主 MWProxyHost，不是原生客户端
        assert kw2["watch"] is True, kw2
        assert kw2["target_kind"] == "host", kw2
        assert "MWProxyHost" in kw2["exe_path"] and "MobileWork.exe" not in kw2["exe_path"], kw2
        assert kw2["ports"] == (7825,), kw2
        import os as _os
        expect_dir = _os.path.normpath("D:/mw-h")
        assert kw2["admin_port"] == 3035 and kw2["data_dir"] == expect_dir, kw2
        assert kw2["launch_args"] == ("--autostart", "--admin-port", "3035",
                                      "--data-dir", expect_dir), kw2
        assert kw2["auth_check"] is False
        # 幂等
        srv.apply_upstream_config(s_host)
        srv.apply_upstream_config(s_host)
        assert up.PORT_FILE == Path("D:/mw-h/model-proxy-port")
        _ok("build_settings/build_upstream_watcher：host 模式看护拉起 MWProxyHost（透传参数）")
    finally:
        _restore(orig)
        _reset_upstream()


def test_host_status_off_in_native() -> None:
    _reset_upstream()
    try:
        st = up.host_status(force=True)
        assert st.get("enabled") is False and st.get("ok") is False
        _ok("host_status：native 模式返回 enabled=False")
    finally:
        _reset_upstream()


def test_host_exe_persistence_and_env() -> None:
    """v1.7.1：host_exe 可持久化 + 环境变量 MW_HOST_EXE 优先。"""
    tmpdir, orig = _with_temp_config()
    try:
        config.save_config_file({"host_exe": "E:/Host/MWProxyHost_v0.3.2.exe"})
        config.invalidate_config_cache()
        s = config.Settings()
        assert s.host_exe == "E:/Host/MWProxyHost_v0.3.2.exe", s.host_exe
        os.environ["MW_HOST_EXE"] = "F:/Env/MWProxyHost.exe"
        config.invalidate_config_cache()
        s2 = config.Settings()
        assert s2.host_exe == "F:/Env/MWProxyHost.exe", s2.host_exe
        _ok("host_exe：配置文件持久化 + MW_HOST_EXE 环境变量优先")
    finally:
        os.environ.pop("MW_HOST_EXE", None)
        _restore(orig)


if __name__ == "__main__":
    test_defaults()
    test_persist_and_read()
    test_env_overrides()
    test_set_upstream_mode_paths()
    test_build_settings_and_watcher()
    test_host_status_off_in_native()
    test_host_exe_persistence_and_env()
    print(f"\n全部通过：{PASS} 项")
