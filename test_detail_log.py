"""v1.5.4 回归测试：detail_log 按月分文件 + config host 持久化。"""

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
        import datetime
        detail_log.write_detail({"n": 1})
        detail_log.close()
        files = list(Path(self._root).glob("logs/*.log"))
        expect = datetime.datetime.now().strftime("%Y-%m") + ".log"
        self.assertEqual(files[0].name, expect)

    def test_month_switch_reopens(self):
        detail_log.write_detail({"n": 1})
        # 模拟跨月：改 _current_key 返回上个月
        import datetime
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
