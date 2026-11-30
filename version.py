"""版本控制模块 —— 全项目单一版本来源。

所有组件（server.py / server_gui.py / HTTP 端点）都从这里读取版本，
避免版本号散落各处导致不一致。发布新版本只需修改 __version__ 并在
HISTORY 中追加记录。
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# 版本信息（发布新版本时修改这里）
# ---------------------------------------------------------------------------

__version__ = "1.1.0"

#: 构建/发布日期（每次发布时更新）
BUILD_DATE = "2026-11-30"

#: 版本阶段：dev（开发）/ alpha / beta / stable
STAGE = "stable"


# ---------------------------------------------------------------------------
# 变更历史（按时间倒序）
# ---------------------------------------------------------------------------

HISTORY: list[dict[str, str]] = [
    {
        "version": "1.1.0",
        "date": "2026-11-30",
        "changes": (
            "新增版本控制模块 version.py；新增 GET /version 端点；"
            "GUI 主界面显示版本信息；日志带日期与大模型名称；"
            "日志面板 2000 行上限；双击日志查看详情；模型清单右键复制；"
            "新增并发压测脚本与评估报告。"
        ),
    },
    {
        "version": "1.0.0",
        "date": "2026-11-27",
        "changes": "初版：OpenAI 兼容 Web Services API，GUI 服务端与全部测试。",
    },
]


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def full_version() -> str:
    """完整版本字符串，如 1.1.0-stable（dev/alpha/beta 时带后缀）。"""
    if STAGE in ("stable", ""):
        return __version__
    return f"{__version__}-{STAGE}"


def version_info() -> dict:
    """完整版本信息字典（HTTP API 使用）。"""
    return {
        "server": "mobilework-openai-api",
        "version": __version__,
        "full_version": full_version(),
        "stage": STAGE,
        "build_date": BUILD_DATE,
        "history": HISTORY,
    }
