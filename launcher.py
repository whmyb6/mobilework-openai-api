"""PyInstaller 打包入口：双击 exe 即以 GUI 模式启动服务。

行为：
- 默认端口 8788（可用 --port 覆盖；exe 由任务计划/注册表 Run 启动时也默认 8788）；
- 日志默认写到 exe 同目录 logs/ 下的 server_gui.log（可 --logfile 覆盖为相对路径）；
- GUI 启动后自动开始 300ms 自动启动服务，关闭/最小化窗口隐藏到托盘。

用法：
    打包后的 exe --port 8789            # 指定端口
    打包后的 exe                        # 默认 8788
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# 单实例守卫（v1.6.9）
# ---------------------------------------------------------------------------
# 同一端口只允许一个服务实例；重复启动时弹出提示窗口后退出。
# 判定顺序：先 HTTP 预检（早于 PyInstaller 自迁移，避免重复解包残留临时目录），
# 再抢命名互斥量（原子，覆盖并发双击）；两者都不通过即提示并退出。
_PORT_DEFAULT = 8788


def _default_port(argv: list[str] | None = None) -> int:
    """从命令行参数里预解析端口（--port / --port=），失败回落 8788。"""
    tokens = list(sys.argv[1:] if argv is None else argv)
    for i, tok in enumerate(tokens):
        if tok == "--port" and i + 1 < len(tokens):
            try:
                return int(tokens[i + 1])
            except ValueError:
                return _PORT_DEFAULT
        if tok.startswith("--port="):
            try:
                return int(tok.split("=", 1)[1])
            except ValueError:
                return _PORT_DEFAULT
    return _PORT_DEFAULT


def _precheck_running(port: int) -> bool:
    """启动前 HTTP 预检：同端口已有本服务在响应 → 弹提示返回 True。

    放在自迁移之前：重复启动不必再解包一份临时目录。
    """
    import single_instance as si

    if not si.is_service_running(port):
        return False
    si.show_already_running(port)
    return True


def _acquire_instance_lock(port: int) -> bool:
    """抢命名互斥量：成功返回 True；已被其它实例持有则弹提示返回 False。

    放在自迁移之后：真正要常驻的进程才持锁（自迁移父进程立刻 os._exit(0)，
    不持有互斥量，避免误伤它拉起的子进程）。
    """
    import single_instance as si

    lock = si.try_acquire(port)
    if lock is None:
        si.show_already_running(port)
        return False
    si._HELD[int(port)] = lock
    return True


# ---------------------------------------------------------------------------
# onefile 解包目录自迁移（v1.6.6）
# ---------------------------------------------------------------------------
# PyInstaller onefile 的 _MEIxxxxxx 解包目录由 bootloader 在启动阶段决定。
# 写死 --runtime-tmpdir 绝对路径 → exe 移动后不跟随；写相对路径 → 按 CWD 解析，
# 开机自启(CWD=System32)时会启动失败；6.22.3 无 %EXEDIR% 占位符。
# 方案：不写死路径，启动时若发现解包目录不在 <exe目录>\system-temp 下，就带着
# TMP/TEMP 指向该目录重新拉起自己一次，让 bootloader 在新位置解包。
_TMPDIR_NAME = "system-temp"
_REEXEC_ENV = "_MWAPI_REEXEC"
_PYI_INHERIT_VARS = (
    "_PYI_APPLICATION_HOME_DIR",
    "_PYI_PARENT_PROCESS_LEVEL",
    "_PYI_ARCHIVE_FILE",
)


def _runtime_tmpdir_ok(meipass: str | None, exe: str) -> bool:
    """当前解包目录是否已位于 <exe 目录>\\system-temp 下。"""
    if not meipass:
        return True
    try:
        target = (Path(exe).resolve().parent / _TMPDIR_NAME).resolve()
        return Path(meipass).resolve().parent == target
    except Exception:
        return False


def _reexec_creationflags() -> int:
    """自迁移重新拉起子进程时使用的创建标志。

    v1.6.8：早期版本用裸 Popen，重拉起的子进程继承父级（任务计划/终端/
    后台 shell）的进程组与控制台；父进程 os._exit(0) 后，一旦外层 shell
    或启动端的会话结束，子进程会被一并回收，表现为 8788 服务"过几分钟
    就消失"、手机端 connect ECONNREFUSED。Windows 下显式脱离进程组与
    控制台，使服务进程独立于启动它的 shell 存活（与本程序是常驻 GUI
    服务、不需要控制台 stdin/stdout 的场景一致）。
    抽成纯函数便于回归测试断言，不实际启动进程。
    """
    if os.name != "nt":
        return 0
    flags = 0
    flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
    return flags


def _relocate_runtime_tmpdir() -> None:
    """让 onefile 解包目录随 exe 移动；失败时静默就地继续，不阻断启动。"""
    if not getattr(sys, "frozen", False) or not hasattr(sys, "_MEIPASS"):
        return
    exe = sys.executable
    if _runtime_tmpdir_ok(getattr(sys, "_MEIPASS", None), exe):
        return
    if os.environ.get(_REEXEC_ENV) == "1":
        return
    try:
        tmpdir = Path(exe).resolve().parent / _TMPDIR_NAME
        tmpdir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["TMP"] = str(tmpdir)
        env["TEMP"] = str(tmpdir)
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        env[_REEXEC_ENV] = "1"
        for k in _PYI_INHERIT_VARS:
            env.pop(k, None)
        subprocess.Popen(
            [exe, *sys.argv[1:]], env=env, close_fds=True,
            creationflags=_reexec_creationflags(),
        )
        os._exit(0)
    except Exception:
        return


def main() -> int:
    # 单实例守卫（v1.6.9）：同一端口只允许一个实例，重复启动弹提示后退出。
    # 两步判定：① 自迁移前先 HTTP 预检（重复启动不再二次解包）；
    # ② 自迁移后抢命名互斥量（并发双击只放行一个，由操作系统保证原子性）。
    # --self-test 为诊断入口，不参与单实例限制。
    is_gui_run = "--self-test" not in sys.argv[1:]
    if is_gui_run and _precheck_running(_default_port()):
        return 0
    _relocate_runtime_tmpdir()  # 必须在任何副作用（建目录/起服务）之前
    if is_gui_run and not _acquire_instance_lock(_default_port()):
        return 0
    parser = argparse.ArgumentParser(
        prog="mobilework-openai-api",
        description="MobileWork OpenAI 兼容服务（GUI 托盘版）")
    parser.add_argument("--host", default=None, help="绑定地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8788,
                        help="监听端口（默认 8788）")
    parser.add_argument("--logfile", default=None,
                        help="日志文件（默认 exe 目录下 logs/server_gui.log）")
    parser.add_argument("--require-auth", action="store_true",
                        help="启用 API Key 鉴权")
    parser.add_argument("--no-cors", action="store_true",
                        help="关闭 CORS 响应头")
    parser.add_argument("--self-test", action="store_true",
                        help="运行自检后退出（不启动界面）")
    args, _ = parser.parse_known_args()

    # 日志默认写到 exe 同级 logs/ 目录；按目录创建
    if not args.logfile:
        logs_dir = os.path.join(ROOT_DIR, "logs")
        try:
            os.makedirs(logs_dir, exist_ok=True)
        except OSError:
            logs_dir = ROOT_DIR
        args.logfile = os.path.join(logs_dir, "server_gui.log")

    # 统一走 server.py 的入口（--gui），复用既有构建流程：
    # 注意 server.py 的 build_parser 已含 --logfile/--gui/--host/--port，
    # 不能经 server_gui.main()（会重复 add --logfile 导致参数冲突）。
    sys.path.insert(0, ROOT_DIR)
    import server
    if args.self_test:
        return server.main(["--self-test"])
    argv: list[str] = ["--gui"]
    # 仅显式传入 --host 时透传；未传则省略，由 server.py 回落
    # Settings.host（环境变量 MW_API_HOST > settings.json 的 host > 127.0.0.1），
    # 从而支持在配置文件中固化监听地址（如 0.0.0.0 局域网访问）。
    if args.host:
        argv += ["--host", args.host]
    argv += ["--port", str(args.port)]
    argv += ["--logfile", args.logfile]
    if args.require_auth:
        argv += ["--require-auth"]
    if args.no_cors:
        argv += ["--no-cors"]
    return server.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
