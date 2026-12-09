"""v1.5.4+ 回归测试：detail_log 按月分文件 + 轮转/截断 + config host 持久化。"""

import datetime
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

# 确保从项目目录导入
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import detail_log
import config as cfg


class TestDetailLog(unittest.TestCase):
    """验证详细日志按月分文件、追加写入、JSON 行格式。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._root = Path(self._tmp.name)
        # 用临时目录模拟 exe 根目录：原始 _log_dir() 的返回值就是 <root>/logs，
        # 因此这里补丁成 <tmp>/logs，断言仍查 <tmp>/logs/*.log
        self._orig_dir = detail_log._log_dir
        detail_log._log_dir = lambda: Path(self._root) / "logs"

    def tearDown(self):
        detail_log._log_dir = self._orig_dir
        detail_log.close()
        self._tmp.cleanup()

    def test_write_creates_monthly_file(self):
        detail_log.write_detail({"kind": "http_request", "summary": "POST /v1/chat/completions (100ms)"})
        detail_log.close()
        files = list(Path(self._root).glob("logs/*.log"))
        self.assertEqual(len(files), 1, "应生成一个日志文件")
        lines = files[0].read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(rec["kind"], "http_request")
        self.assertIn("ts", rec, "应自动补充时间戳")

    def test_append_not_truncate(self):
        detail_log.write_detail({"n": 1})
        detail_log.write_detail({"n": 2})
        detail_log.close()
        files = list(Path(self._root).glob("logs/*.log"))
        lines = files[0].read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 2, "追加写入，不应覆盖历史")

    def test_filename_uses_month(self):
        detail_log.write_detail({"n": 1})
        detail_log.close()
        files = list(Path(self._root).glob("logs/*.log"))
        expect = datetime.datetime.now().strftime("%Y-%m") + ".log"
        self.assertEqual(files[0].name, expect)

    def test_month_switch_reopens(self):
        detail_log.write_detail({"n": 1})
        # 模拟跨月：改 _current_key 返回上个月
        orig = detail_log._current_key
        detail_log._current_key = lambda: "1999-01"
        detail_log.write_detail({"n": 2})
        detail_log._current_key = orig
        detail_log.close()
        files = sorted(Path(self._root).glob("logs/*.log"))
        self.assertEqual(len(files), 2, "跨月应生成第二个文件")

    def test_off_switch_no_file(self):
        detail_log.ENABLED = False
        try:
            detail_log.write_detail({"n": 1})
            detail_log.close()
            files = list(Path(self._root).glob("logs/*.log"))
            self.assertEqual(len(files), 0, "ENABLED=False 时不写文件")
        finally:
            detail_log.ENABLED = True


class TestDetailLogRotation(unittest.TestCase):
    """v1.6.1：大小轮转、保留上限、字段截断。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._root = Path(self._tmp.name)
        self._orig_dir = detail_log._log_dir
        detail_log._log_dir = lambda: Path(self._root) / "logs"
        # 记住原始配置以便恢复
        self._orig_max = detail_log.MAX_FILE_BYTES
        self._orig_files = detail_log.MAX_FILES
        self._orig_field = detail_log.MAX_FIELD_CHARS

    def tearDown(self):
        detail_log._log_dir = self._orig_dir
        detail_log.MAX_FILE_BYTES = self._orig_max
        detail_log.MAX_FILES = self._orig_files
        detail_log.MAX_FIELD_CHARS = self._orig_field
        detail_log.close()
        self._tmp.cleanup()

    def _logs_dir(self):
        return Path(self._root) / "logs"

    def test_rotate_creates_sequenced_files(self):
        """主文件超限后轮转：写满 → .log.1 出现，新数据进主文件。"""
        detail_log.MAX_FILES = 3
        detail_log.MAX_FILE_BYTES = 500  # 500 字节即轮转
        detail_log.write_detail({"kind": "http_request", "payload": "x" * 300})
        detail_log.close()
        # 第一次写入后主文件已有内容；继续写大纪录触发轮转
        detail_log.write_detail({"kind": "http_request", "payload": "y" * 300})
        detail_log.close()
        detail_log.write_detail({"kind": "http_request", "payload": "z" * 300})
        detail_log.close()
        files = sorted(p.name for p in self._logs_dir().glob("*"))
        self.assertTrue(any(f.endswith(".log.1") for f in files), f"应产生轮转文件: {files}")
        # 主文件仍在
        self.assertIn(datetime.datetime.now().strftime("%Y-%m") + ".log", files)

    def test_rotation_caps_file_count(self):
        """轮转文件不超 MAX_FILES 上限（自动删最旧）。"""
        detail_log.MAX_FILES = 3
        detail_log.MAX_FILE_BYTES = 400
        # 写多轮触发多次轮转
        for i in range(6):
            detail_log.write_detail({"kind": "burst", "n": i, "payload": "a" * 200})
            detail_log.close()
        all_files = sorted(p.name for p in self._logs_dir().glob("*"))
        self.assertLessEqual(len(all_files), detail_log.MAX_FILES,
                             f"文件总数不应超过 {detail_log.MAX_FILES}: {all_files}")

    def test_field_truncation(self):
        """超长字段截断并带标记，短字段保留。"""
        detail_log.MAX_FIELD_CHARS = 100
        detail_log.write_detail({
            "short": "ok",
            "long": "x" * 500,
            "list": ["a" * 80, "b" * 80, "c" * 80],
        })
        detail_log.close()
        files = list(self._logs_dir().glob("*.log"))
        rec = json.loads(files[0].read_text(encoding="utf-8").strip().splitlines()[0])
        self.assertEqual(rec["short"], "ok")
        self.assertTrue(rec["long"].endswith("…[truncated]"), f"应带截断标记: {rec['long'][-20:]}")
        self.assertLess(len(rec["long"]), 200)
        # list 超限应被裁（截断标记在列表尾部）
        self.assertTrue(
            any(str(x).endswith("…[truncated]") for x in rec["list"]),
            f"list 应含截断标记: {rec['list']}",
        )

    def test_rotation_preserves_json_lines(self):
        """轮转后主文件仍为合法 JSON 行。"""
        detail_log.MAX_FILES = 3
        detail_log.MAX_FILE_BYTES = 300
        for i in range(5):
            detail_log.write_detail({"kind": "req", "i": i, "payload": "p" * 200})
            detail_log.close()
        main = self._logs_dir() / (datetime.datetime.now().strftime("%Y-%m") + ".log")
        self.assertTrue(main.exists())
        for line in main.read_text(encoding="utf-8").strip().splitlines():
            json.loads(line)  # 每行合法


class TestConfigHost(unittest.TestCase):
    """验证 host 可持久化 + 配置优先于默认值。"""

    def setUp(self):
        self._orig_dir = cfg.config_dir
        self._tmp = tempfile.TemporaryDirectory()
        cfg.config_dir = lambda: Path(self._tmp.name)
        cfg.invalidate_config_cache()
        # 清掉环境变量，避免影响
        self._env = os.environ.pop("MW_API_HOST", None)

    def tearDown(self):
        cfg.config_dir = self._orig_dir
        if self._env is not None:
            os.environ["MW_API_HOST"] = self._env
        cfg.invalidate_config_cache()
        self._tmp.cleanup()

    def test_host_in_persistent_keys(self):
        self.assertIn("host", cfg.PERSISTENT_KEYS)

    def test_save_and_load_host(self):
        cfg.save_config_file({"host": "0.0.0.0"})
        s = cfg.Settings()
        self.assertEqual(s.host, "0.0.0.0")

    def test_default_host(self):
        cfg.save_config_file({})
        s = cfg.Settings()
        self.assertEqual(s.host, "127.0.0.1")

    def test_env_overrides_file(self):
        os.environ["MW_API_HOST"] = "192.168.1.50"
        try:
            cfg.save_config_file({"host": "0.0.0.0"})
            s = cfg.Settings()
            self.assertEqual(s.host, "192.168.1.50", "环境变量应优先于配置文件")
        finally:
            if self._env is not None:
                os.environ["MW_API_HOST"] = self._env
            else:
                os.environ.pop("MW_API_HOST", None)

    def test_detail_log_keys_in_persistent(self):
        self.assertIn("detail_log_max_mb", cfg.PERSISTENT_KEYS)
        self.assertIn("detail_log_max_files", cfg.PERSISTENT_KEYS)
        self.assertIn("detail_log_max_field", cfg.PERSISTENT_KEYS)


class TestDetailLogConfigApplied(unittest.TestCase):
    """v1.6.2：settings.json 的日志阈值必须真正作用到 detail_log 模块。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_dir = cfg.config_dir
        cfg.config_dir = lambda: Path(self._tmp.name)
        cfg.invalidate_config_cache()
        self._orig = (detail_log.MAX_FILE_BYTES, detail_log.MAX_FILES,
                      detail_log.MAX_FIELD_CHARS)
        self._env = {k: os.environ.pop(k, None) for k in (
            "MW_DETAIL_LOG_MAX_MB", "MW_DETAIL_LOG_MAX_FILES",
            "MW_DETAIL_LOG_MAX_FIELD")}

    def tearDown(self):
        cfg.config_dir = self._orig_dir
        cfg.invalidate_config_cache()
        (detail_log.MAX_FILE_BYTES, detail_log.MAX_FILES,
         detail_log.MAX_FIELD_CHARS) = self._orig
        detail_log.close()
        for k, v in self._env.items():
            if v is not None:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_settings_reads_file_values(self):
        cfg.save_config_file({"detail_log_max_mb": 7,
                              "detail_log_max_files": 3,
                              "detail_log_max_field": 500})
        s = cfg.Settings()
        self.assertEqual(s.detail_log_max_mb, 7.0)
        self.assertEqual(s.detail_log_max_files, 3)
        self.assertEqual(s.detail_log_max_field, 500)

    def test_build_settings_keeps_file_values(self):
        import argparse
        import server
        cfg.save_config_file({"detail_log_max_mb": 7,
                              "detail_log_max_files": 3,
                              "detail_log_max_field": 500})
        args = argparse.Namespace(host=None, port=None,
                                  require_auth=False, no_cors=False)
        s = server.build_settings(args)
        self.assertEqual(s.detail_log_max_mb, 7.0)
        self.assertEqual(s.detail_log_max_files, 3)
        self.assertEqual(s.detail_log_max_field, 500)

    def test_apply_config_changes_module_thresholds(self):
        import server
        cfg.save_config_file({"detail_log_max_mb": 7,
                              "detail_log_max_files": 3,
                              "detail_log_max_field": 500})
        server.apply_detail_log_config(cfg.Settings())
        self.assertEqual(detail_log.MAX_FILE_BYTES, 7 * 1024 * 1024)
        self.assertEqual(detail_log.MAX_FILES, 3)
        self.assertEqual(detail_log.MAX_FIELD_CHARS, 500)


if __name__ == "__main__":
    unittest.main(verbosity=2)
