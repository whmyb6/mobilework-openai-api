"""回归测试：单实例守卫（v1.6.9）。

覆盖：
1. 互斥量名按端口区分（8788 生产 / 8789 灰度互不干扰）；
2. launcher 预解析端口（--port / --port= / 缺省 8788）；
3. HTTP 预检 is_service_running 的判定（本服务/其它服务/不可解析/不可达）；
4. 真实命名互斥量互斥语义（Windows：第二次抢占失败，释放后可再抢）；
5. 重复启动走提示弹窗且不继续启动；首次启动放行且不弹窗。
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import launcher
import single_instance as si


class MutexNameTest(unittest.TestCase):
    def test_mutex_name_by_port(self):
        self.assertEqual(si.mutex_name(8788), si.MUTEX_PREFIX + "8788")
        self.assertNotEqual(si.mutex_name(8788), si.mutex_name(8789))


class DefaultPortTest(unittest.TestCase):
    def test_default_port_fallback(self):
        self.assertEqual(launcher._default_port([]), 8788)

    def test_default_port_space_form(self):
        self.assertEqual(launcher._default_port(["--port", "8789"]), 8789)

    def test_default_port_equals_form(self):
        self.assertEqual(launcher._default_port(["--port=8790"]), 8790)

    def test_default_port_invalid_fallback(self):
        self.assertEqual(launcher._default_port(["--port", "abc"]), 8788)


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, _n: int = -1) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ServiceRunningProbeTest(unittest.TestCase):
    """is_service_running：只认 /health 上 server 字段匹配的应答。"""

    def test_probe_matches_own_service(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=_FakeResp({"status": "ok",
                                                "server": si.SERVICE_NAME})):
            self.assertTrue(si.is_service_running(8788))

    def test_probe_other_server_not_matched(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=_FakeResp({"status": "ok",
                                                "server": "other-app"})):
            self.assertFalse(si.is_service_running(8788))

    def test_probe_bad_json_not_matched(self):
        resp = mock.MagicMock()
        resp.read.return_value = b"<html>not json</html>"
        resp.__enter__.return_value = resp
        with mock.patch("urllib.request.urlopen", return_value=resp):
            self.assertFalse(si.is_service_running(8788))

    def test_probe_unreachable(self):
        with mock.patch("urllib.request.urlopen",
                        side_effect=ConnectionRefusedError("refused")):
            self.assertFalse(si.is_service_running(8788))


class _PatchSingleInstanceMixin:
    """测试收尾统一释放进程内互斥量句柄，避免相互干扰。"""

    def tearDown(self) -> None:  # noqa: D401
        si.release()
        super().tearDown()


@unittest.skipUnless(os.name == "nt", "Windows 命名互斥量语义")
class RealMutexTest(_PatchSingleInstanceMixin, unittest.TestCase):
    """真实 CreateMutexW：同进程再次抢占须失败，释放后可再抢占。"""

    def test_second_acquire_fails_until_release(self):
        si.release()
        port = 18788  # 用测试专用端口，绝不影响生产/灰度互斥量
        first = si.try_acquire(port)
        self.assertIsNotNone(first, "首次抢占应成功")
        si._HELD[port] = first  # 模拟 launcher 持锁注册，便于统一 release
        try:
            second = si.try_acquire(port)
            self.assertIsNone(second, "同名互斥量已存在时第二次抢占必须失败")
        finally:
            si.release(port)
        again = si.try_acquire(port)
        self.assertIsNotNone(again, "释放后应可重新抢占")
        si.release(port)

    def test_ensure_single_instance_idempotent_in_process(self):
        si.release()
        port = 18789
        ok1, reason1 = si.ensure_single_instance(port)
        self.assertTrue(ok1)
        self.assertEqual(reason1, "ok")
        try:
            ok2, reason2 = si.ensure_single_instance(port)
            self.assertTrue(ok2, "同进程重复调用应为幂等放行")
            self.assertEqual(reason2, "ok")
        finally:
            si.release(port)


class LauncherGuardFlowTest(unittest.TestCase):
    """launcher 守卫流程：重复启动弹提示并返回 False；首次放行不弹窗。"""

    def test_precheck_running_shows_dialog(self):
        with mock.patch.object(si, "is_service_running", return_value=True), \
                mock.patch.object(si, "show_already_running") as dlg:
            self.assertTrue(launcher._precheck_running(8788))
            dlg.assert_called_once_with(8788)

    def test_precheck_not_running_no_dialog(self):
        with mock.patch.object(si, "is_service_running", return_value=False), \
                mock.patch.object(si, "show_already_running") as dlg:
            self.assertFalse(launcher._precheck_running(8788))
            dlg.assert_not_called()

    def test_acquire_lock_failure_shows_dialog(self):
        si.release()
        with mock.patch.object(si, "try_acquire", return_value=None), \
                mock.patch.object(si, "show_already_running") as dlg:
            self.assertFalse(launcher._acquire_instance_lock(8788))
            dlg.assert_called_once_with(8788)

    def test_acquire_lock_success_no_dialog(self):
        si.release()
        fake = si.InstanceLock(8788, None)
        with mock.patch.object(si, "try_acquire", return_value=fake), \
                mock.patch.object(si, "show_already_running") as dlg:
            try:
                self.assertTrue(launcher._acquire_instance_lock(8788))
                dlg.assert_not_called()
            finally:
                si.release(8788)


class AlreadyRunningMessageTest(unittest.TestCase):
    def test_message_contains_port(self):
        title, text = si.already_running_message(8789)
        self.assertIn("8789", text)
        self.assertIn("已在运行", text)
        self.assertTrue(title)


if __name__ == "__main__":
    unittest.main(verbosity=2)
