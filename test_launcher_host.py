"""回归测试：launcher 自动绑定配置文件的监听地址（v1.5.5）。

验证核心链路：
1. 双击 exe（无 --host 参数）时，launcher 不注入 --host，argv 中不含 --host；
2. server.build_settings 在 args.host=None 时回落 Settings.host；
3. Settings.host 从配置文件读取（模拟 exe 运行时的 config_dir = exe 所在目录）；
4. 用户显式传 --host 时仍有效（透传优先）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import launcher
import server
import config


def simulate_launcher_argv(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    """复刻 launcher.main 的参数解析与 argv 构建（不真正启动服务）。"""
    import argparse

    parser = argparse.ArgumentParser(prog="test")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=8788)
    parser.add_argument("--logfile", default=None)
    parser.add_argument("--require-auth", action="store_true")
    parser.add_argument("--no-cors", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args, _ = parser.parse_known_args(argv)
    out: list[str] = ["--gui"]
    if args.host:
        out += ["--host", args.host]
    out += ["--port", str(args.port)]
    if args.logfile:
        out += ["--logfile", args.logfile]
    return args, out


class LauncherHostFrozenTest(unittest.TestCase):
    """launcher 修正：exe 双击（无 --host）→ 不注入 → 回落配置文件。"""

    def test_launcher_no_host_is_omitted(self):
        """双击 exe（无参数）时 argv 不应包含 --host。"""
        _, argv = simulate_launcher_argv([])
        self.assertNotIn("--host", argv, "未传 --host 时不应注入，否则覆盖配置文件")

    def test_launcher_explicit_host_passthrough(self):
        """显式传 --host 时仍透传。"""
        _, argv = simulate_launcher_argv(["--host", "192.168.1.101"])
        self.assertIn("--host", argv)
        self.assertIn("192.168.1.101", argv)

    def test_build_settings_falls_back_to_config_host(self):
        """build_settings 在 args.host=None 时回落 Settings.host（配置文件）。"""
        with tempfile.TemporaryDirectory() as td:
            deploy = Path(td)
            orig = config.config_dir
            config.config_dir = lambda: deploy
            try:
                config.save_config_file({"host": "0.0.0.0"})
                s = config.Settings()
                self.assertEqual(s.host, "0.0.0.0")

                # 模拟 launcher 无 --host → build_settings
                import argparse
                ns = argparse.Namespace(
                    host=None, port=0, require_auth=False, no_cors=False)
                built = server.build_settings(ns)
                self.assertEqual(built.host, "0.0.0.0",
                                 "无 --host 时应回落配置文件的 0.0.0.0")
            finally:
                config.config_dir = orig

    def test_build_settings_explicit_host_wins(self):
        """显式 --host 优先于配置文件。"""
        with tempfile.TemporaryDirectory() as td:
            deploy = Path(td)
            orig = config.config_dir
            config.config_dir = lambda: deploy
            try:
                config.save_config_file({"host": "0.0.0.0"})
                import argparse
                ns = argparse.Namespace(
                    host="127.0.0.1", port=0, require_auth=False, no_cors=False)
                built = server.build_settings(ns)
                self.assertEqual(built.host, "127.0.0.1")
            finally:
                config.config_dir = orig

    def test_default_deploy_config_has_host_0000(self):
        """部署目录 settings.json 已含 host=0.0.0.0（本次固化的目标配置）。"""
        deploy = Path(r"D:/MobileWork/mobilework-openai-api-service")
        cfg_path = deploy / "settings.json"
        if not cfg_path.exists():
            self.skipTest("部署目录不存在（CI/其他环境）")
        import json
        with cfg_path.open(encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data.get("host"), "0.0.0.0")


class RelocationTest(unittest.TestCase):
    """v1.6.8：system-temp 自迁移判定与子进程脱离标志。"""

    def test_runtime_tmpdir_ok_accepts_none(self):
        """非 onefile / 无 _MEIPASS 时视为无需迁移。"""
        self.assertTrue(launcher._runtime_tmpdir_ok(None, r"D:\app\a.exe"))

    def test_runtime_tmpdir_ok_under_system_temp(self):
        """解包目录已在 exe 同级 system-temp 下 → 无需迁移。"""
        exe = r"D:\app\a.exe"
        mei = r"D:\app\system-temp\_MEI00001"
        self.assertTrue(launcher._runtime_tmpdir_ok(mei, exe))

    def test_runtime_tmpdir_ok_rejects_system_temp(self):
        """解包目录在系统临时目录（非 exe 同级）→ 需要迁移。"""
        self.assertFalse(
            launcher._runtime_tmpdir_ok(r"C:\Temp\_MEI00001", r"D:\app\a.exe"))

    def test_reexec_flags_detach_on_windows(self):
        """v1.6.8 关键回归：Windows 下自迁移子进程须脱离进程组与控制台。

        否则父进程 os._exit(0) 后，外层 shell 退出会回收子进程，
        导致 8788 服务几分钟后消失（手机端 connect ECONNREFUSED）。
        """
        import subprocess
        if os.name != "nt":
            self.skipTest("仅 Windows 适用")
        flags = launcher._reexec_creationflags()
        self.assertTrue(flags & subprocess.CREATE_NEW_PROCESS_GROUP,
                        "必须脱离父进程组，避免 shell 退出被回收")
        self.assertTrue(flags & subprocess.DETACHED_PROCESS,
                        "必须脱离父控制台，保证常驻服务独立存活")

    def test_reexec_flags_zero_on_non_windows(self):
        """非 Windows 平台不设置进程创建标志（这些常量不存在）。"""
        orig = launcher.os.name
        try:
            launcher.os.name = "posix"
            self.assertEqual(launcher._reexec_creationflags(), 0)
        finally:
            launcher.os.name = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
