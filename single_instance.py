"""单实例守卫：同一端口只允许一个服务实例运行，重复启动时弹出提示窗口。

实现分三层：
1. HTTP 预检（is_service_running）：读取 /health 确认同端口本服务已响应。
   用于在 PyInstaller 自迁移之前就快速拦截重复启动（避免二次解包、残留临时目录）。
2. Windows 命名互斥量（try_acquire）：CreateMutexW + ERROR_ALREADY_EXISTS，
   由操作系统保证原子性，覆盖「同时双击两次」的并发竞争场景。
   互斥量名按端口区分：8788 生产与 8789 灰度可并存，同端口才互斥。
3. 原生提示框（show_already_running）：user32.MessageBoxW，不依赖 tkinter，
   在 GUI 窗口创建之前即可弹出。

非 Windows 平台自动降级：仅保留 HTTP 预检，互斥量为空实现。
"""

from __future__ import annotations

import json
import os
import urllib.request

#: 与 server.py 的 SERVER_NAME 保持一致，用于确认 /health 应答方是本服务
SERVICE_NAME = "mobilework-openai-api"

#: 命名互斥量前缀（Local\ 命名空间：仅当前登录会话内互斥，符合单机常驻服务语义）
MUTEX_PREFIX = "Local\\MobileWorkOpenAIAPI_SingleInstance_"

#: ERROR_ALREADY_EXISTS（CreateMutexW 发现同名互斥量已存在）
_ERROR_ALREADY_EXISTS = 183

#: MessageBox 样式：确定按钮 + 信息图标 + 置顶 + 抢占前台
_MB_FLAGS = 0x0 | 0x40 | 0x40000 | 0x10000

#: 进程内已持有的锁（按端口）：保持句柄存活直至进程退出
_HELD: dict[int, "InstanceLock"] = {}


def _kernel32():
    """加载 kernel32 并声明互斥量相关函数签名（64 位句柄必须声明 argtypes，
    否则 Python int 按 C int 传参会被截断，CloseHandle 无效导致互斥量泄漏）。"""
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.argtypes = [
        wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateMutexW.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    return k


def _close_handle(handle: object | None) -> None:
    """关闭句柄（失败静默；句柄为空则忽略）。"""
    if not handle or os.name != "nt":
        return
    try:
        _kernel32().CloseHandle(handle)
    except Exception:  # noqa: BLE001
        pass


class InstanceLock:
    """已持有的单实例互斥量句柄包装。"""

    def __init__(self, port: int, handle: object | None) -> None:
        self.port = int(port)
        self._handle = handle

    @property
    def held(self) -> bool:
        return self._handle is not None

    def release(self) -> None:
        """显式释放句柄（进程退出时由操作系统自动回收，无需手动调用）。"""
        handle = self._handle
        self._handle = None
        _close_handle(handle)


def mutex_name(port: int) -> str:
    """互斥量名：按端口区分，保证 8788/8789 等不同端口实例可共存。"""
    return f"{MUTEX_PREFIX}{int(port)}"


def is_service_running(port: int, timeout: float = 0.8) -> bool:
    """同端口是否已有本服务在响应 /health（只读探测，无副作用）。"""
    url = f"http://127.0.0.1:{int(port)}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read(4096)
    except Exception:  # noqa: BLE001
        return False
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("server") == SERVICE_NAME


def try_acquire(port: int) -> InstanceLock | None:
    """尝试独占 <port> 的单实例互斥量。

    :returns: 成功返回 InstanceLock；已被其它实例持有返回 None。
    """
    if os.name != "nt":
        # 非 Windows：降级为空锁（仅依赖 HTTP 预检）
        return InstanceLock(port, None)
    try:
        import ctypes

        kernel32 = _kernel32()
        handle = kernel32.CreateMutexW(None, True, mutex_name(port))
        err = ctypes.get_last_error()
    except Exception:  # noqa: BLE001
        # ctypes 不可用时降级：放行，避免误伤启动
        return InstanceLock(port, None)
    if not handle:
        return InstanceLock(port, None)
    if err == _ERROR_ALREADY_EXISTS:
        # 同名互斥量已存在：已有实例在运行/启动中，关闭本次打开的句柄
        _close_handle(handle)
        return None
    return InstanceLock(port, handle)


def ensure_single_instance(port: int) -> tuple[bool, str]:
    """确保当前进程是 <port> 的唯一服务实例。

    :returns: (是否可继续启动, reason)
        reason == "ok"       拿到了独占（或本进程已持有，幂等）
        reason == "running"  同端口已有本服务在 /health 上响应
        reason == "duplicate" 互斥量已被其它实例持有（并发启动的另一实例）
    """
    port = int(port)
    existing = _HELD.get(port)
    if existing is not None:
        return True, "ok"  # 同进程重复调用：幂等
    if is_service_running(port):
        return False, "running"
    lock = try_acquire(port)
    if lock is None:
        return False, "duplicate"
    _HELD[port] = lock
    return True, "ok"


def release(port: int | None = None) -> None:
    """释放单实例锁（测试收尾/退出时用；不传 port 释放全部）。"""
    if port is None:
        locks = list(_HELD.values())
        _HELD.clear()
    else:
        lock = _HELD.pop(int(port), None)
        locks = [lock] if lock is not None else []
    for lock in locks:
        lock.release()


def already_running_message(port: int) -> tuple[str, str]:
    """重复启动提示框的（标题, 正文）。"""
    title = "MobileWork OpenAI 兼容服务"
    text = (
        f"服务已在运行或正在启动中（端口 {int(port)}），无需重复启动。\n\n"
        "当前已有 MobileWork OpenAI 兼容服务实例在运行，\n"
        "请直接使用现有服务窗口或系统托盘图标。\n\n"
        "本窗口将自动关闭。"
    )
    return title, text


def _message_box(title: str, text: str) -> None:
    """原生 Windows 消息框（单独抽出便于单元测试替换）。"""
    if os.name != "nt":
        return
    import ctypes

    ctypes.windll.user32.MessageBoxW(None, text, title, _MB_FLAGS)


def show_already_running(port: int) -> None:
    """弹出『服务已在运行』提示框（阻塞至用户点击确定）。"""
    title, text = already_running_message(port)
    try:
        _message_box(title, text)
    except Exception:  # noqa: BLE001
        # 弹窗失败（无桌面会话等）不阻断退出
        pass
