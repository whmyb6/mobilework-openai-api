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
import sys

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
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
