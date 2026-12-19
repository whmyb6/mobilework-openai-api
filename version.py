"""版本控制模块 —— 全项目单一版本来源。

所有组件（server.py / server_gui.py / HTTP 端点）都从这里读取版本，
避免版本号散落各处导致不一致。发布新版本只需修改 __version__ 并在
HISTORY 中追加记录。
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# 版本信息（发布新版本时修改这里）
# ---------------------------------------------------------------------------

__version__ = "1.7.3"

#: 构建/发布日期（每次发布时更新）
BUILD_DATE = "2026-12-19"

#: 版本阶段：dev（开发）/ alpha / beta / stable
STAGE = "stable"


# ---------------------------------------------------------------------------
# 变更历史（按时间倒序）
# ---------------------------------------------------------------------------

HISTORY: list[dict[str, str]] = [
    {
        "version": "1.7.3",
        "date": "2026-12-19",
        "changes": (
            "修复 v1.7.2 打包环境切换导致系统托盘丢失的回归：恢复带 pystray 0.19.5 的 _pack_env "
            "打包链重打 exe（v1.7.2 误用系统 Python3.11 打包，PYZ 未收集 pystray，运行时 import "
            "失败 → tray_enabled=False → 关闭窗口直接停服务、最小化不再隐藏到托盘）；"
            "① _init_tray 区分 ModuleNotFoundError（明确报『pystray 未随 exe 打包』并升为 error 级）"
            "与其他依赖异常，避免缺包再被静默降级；"
            "② _append_log 补捕获 ValueError 并置空 _logfh，防止退出期写 closed file 抛异常中断 "
            "_pump 调度链（v1.7.2 起托盘菜单回调走 _call_in_ui/_pump，UI 泵停会导致托盘菜单无响应）。"
            "验收：打包后 CArchiveReader 校验 PYZ 含 pystray 全套模块、GUI 日志首行为『系统托盘已就绪』。"
        ),
    },
    {
        "version": "1.7.2",
        "date": "2026-12-19",
        "changes": (
            "设置面板与文案清理 + 修复「重新选择启动 exe / 保存并重启服务后配置未生效」："
            "① 文案去版本号：设置面板单选项改为「自建 MWProxyHost（独立登录态）」，保存日志/提示/README "
            "同步去掉写死的 _v0.3.2（宿主会迭代，版本号由实际 exe 路径体现）；"
            "② config.resolve_host_exe：host_exe 默认值不再写死 MWProxyHost_v0.3.2.exe，改为自动解析 "
            r"D:\MobileWork\mw-proxy-host\dist 下版本号最高的 MWProxyHost_v*.exe（目录/文件缺失回落 "
            "MWProxyHost.exe），环境变量 MW_HOST_EXE 与 settings.json 的 host_exe 优先；"
            "③ 修复保存并重启后服务起不来：GUI 工作线程（重启停服、启动服务、服务循环退出、模型清单加载、"
            "托盘菜单回调）原先直接调用 root.after（Tk 非线程安全，异常/阻塞即导致服务停在已停止状态），"
            "现改为线程安全 _call_in_ui 队列投递，由主线程 _pump 统一执行；_reload_and_start 主线程重载 "
            "settings.json 并复位 running 后重建 httpd/watchdog；_start_worker 补兜底异常并把启动失败写入日志。"
        ),
    },
    {
        "version": "1.7.1",
        "date": "2026-12-19",
        "changes": (
            "看护机制同步支持两种客户端（上游来源切换后，拉起/重启/探活按当前目标走）："
            "① 新增配置 host_exe（自建宿主 MWProxyHost_v0.3.2.exe 路径，默认 "
            r"D:\MobileWork\mw-proxy-host\dist\MWProxyHost_v0.3.2.exe，环境变量 MW_HOST_EXE 优先、"
            "settings.json 持久化）；② server.build_upstream_watcher：host 模式不再关闭看护，"
            "改为 target_kind=host、exe_path=host_exe、候选端口 host_port，并透传拉起参数 "
            "`--autostart --admin-port <adm> --data-dir <dir>`、控制面端口/数据目录/窗口标题关键字；"
            "③ watchdog.py 泛化看护目标：_exe_name/_target_label 按目标 exe 命名，host 模式"
            "深度判活改调宿主控制面 POST /probe（native 仍为 probe_chat），窗口状态识别兼容宿主"
            "tkinter 窗口（TkTopLevel + 模型签名代理宿主/MWProxyHost 标题），拉起时带参数改用 "
            "ShellExecuteW 原样透传（explorer.exe 会丢参数），清理宿主数据目录下的 Electron 锁；"
            "④ server_gui.py 设置面板新增「宿主程序路径」输入 + 浏览/测试 + 存在性提示，"
            "保存写入 host_exe；看护文案改为通用（原生模式→MobileWork.exe，host 模式→MWProxyHost）；"
            "⑤ host 模式两个实测坑：--autostart 启动时主窗口隐藏（TkTopLevel 不可见），"
            "不能判「无窗口→失效→反复重启」（改为进程存在即视为 main_window 存活）；"
            "taskkill 只杀 GUI exe 会留下 Node 核心占着 7821/3031，拉起前先向控制面 "
            "POST /shutdown 优雅关闭孤儿核心并等控制面下线；数据目录 ~ 先展开为绝对路径再透传。"
        ),
    },
    {
        "version": "1.7.0",
        "date": "2026-12-19",
        "changes": (
            "新增「上游来源」设置（设置面板单选项）：可在 ① 原生 MobileWork 客户端"
            "（~/.mobilework/model-proxy-port 自动发现，7820..7823 回退，默认，行为不变）"
            "与 ② 自建 MWProxyHost_v0.3.2（独立登录态，端口默认 7821、控制面 3031、"
            "数据目录 ~/.mobilework-host）之间切换。实现：config.py 新增 "
            "upstream_mode / host_port / host_admin_port / host_data_dir（环境变量 "
            "MW_UPSTREAM_MODE / MW_HOST_PORT / MW_HOST_ADMIN_PORT / MW_HOST_DATA_DIR 优先，"
            "settings.json 持久化）；mw_upstream.py 新增 set_upstream_mode / "
            "current_upstream_target / host_status（宿主 /status 探活，带 5s 缓存），"
            "按模式切换 PORT_FILE / PROVIDERS_FILE / OFFICIAL_PROVIDERS_FILE / FALLBACK_PORTS，"
            "health() 返回 mode 与 host 状态；server.py 新增 apply_upstream_config / "
            "build_upstream_watcher（host 模式关闭看护、不拉起原生 MobileWork.exe），"
            "/health 返回 upstream_mode；server_gui.py 设置面板加入「上游来源」单选、"
            "宿主端口/控制面端口/数据目录输入与实时状态（端口文件/providers.jsonc/宿主在线/账号/"
            "登录态/模型数）。"
        ),
    },
    {
        "version": "1.6.9",
        "date": "2026-12-18",
        "changes": (
            "新增单实例守卫：同一端口只允许一个服务运行，重复启动（双击 exe 第二次）"
            "弹出提示窗口后自动退出，不再打开第二个空白窗口/抢占端口失败。实现新增 "
            "single_instance.py：① 启动前 HTTP 预检 /health（确认同端口的本服务已响应，"
            "早于自迁移，重复启动不再二次解包临时目录）；② Windows 命名互斥量 "
            "CreateMutexW + ERROR_ALREADY_EXISTS 原子抢占（覆盖同时双击的并发竞争），"
            "互斥量按端口区分（8788 生产与 8789 灰度可并存）；③ 原生 MessageBoxW "
            "弹窗『服务已在运行』（不依赖 tkinter，GUI 创建前即可提示）。"
        ),
    },
    {
        "version": "1.6.8",
        "date": "2026-12-17",
        "changes": (
            "修复『8788 服务启动后几分钟消失、手机端 connect ECONNREFUSED』回归。"
            "根因：v1.6.6 引入的 system-temp 解包自迁移用裸 subprocess.Popen 重新拉起"
            "子进程，未指定脱离标志，子进程继承父级（后台 shell/终端/任务计划）的"
            "进程组与控制台；父进程 os._exit(0) 后，外层 shell 或启动会话结束时把"
            "子进程一并回收，导致服务空窗、手机连不上。修复：launcher 自迁移 Popen "
            "在 Windows 下加 CREATE_NEW_PROCESS_GROUP|DETACHED_PROCESS，使常驻服务"
            "脱离启动它的 shell 独立存活；抽 _reexec_creationflags 纯函数并补测试。"
        ),
    },
    {
        "version": "1.6.7",
        "date": "2026-12-17",
        "changes": (
            "修复『上游半死导致网关大面积 503』缺陷（P0+P1）。P0 看护半死不救："
            "旧判活用 probe_port（端口能回 404 即算活），而 12-16 故障中 7820 端口"
            "仍在监听、能回 404，但真实 chat 请求卡死，看护误判健康、永不重启。"
            "现 mw_upstream 新增 probe_chat（发最小 chat 请求做深度判活），看护叠加"
            "深度探测：端口可达但连续 3 次（可配）chat 探测失败即判定半死，即使"
            "Ghost/窗口/登录态都『正常』也触发重启；单次失败视为抖动不误杀；"
            "deep_check 可关闭退回纯端口判活。P1 熔断覆盖盲区：旧熔断器只统计 "
            "401/403，client_not_running（代理不可达/半死超时）全程不介入；"
            "现 report_failure 新增 unavailable_failure 参数，该类失败也计入熔断，"
            "瞬时 502 仍不累计；并把 discover_endpoint 探测移到 permit() 之后，"
            "熔断期间零探测直接快速失败，消除慢探测放大延迟。新增看护 3 场景"
            "（共 22）+ 熔断 3 场景（共 13）回归测试。"
        ),
    },
    {
        "version": "1.6.6",
        "date": "2026-12-17",
        "changes": (
            "onefile 解包临时目录改为随 exe 移动：入口 launcher.py 启动时检测 "
            "_MEIPASS，若不在 <exe目录>\\system-temp 下，则带 TMP/TEMP 指向该目录"
            "重新拉起自身一次（PYINSTALLER_RESET_ENVIRONMENT=1 并清理 _PYI 继承变量），"
            "让 bootloader 在 exe 同级 system-temp 下解包。避免写死绝对路径导致 exe "
            "移动后临时目录不跟随、或相对路径在开机自启(CWD=System32)时启动失败；"
            "迁移失败静默就地继续，不阻断启动。packaging.spec 仍不写死 runtime_tmpdir。"
        ),
    },
    {
        "version": "1.6.5",
        "date": "2026-12-14",
        "changes": (
            "修复服务自动拉起主程序『进程存在但无主窗口/无 7820 端口』的问题："
            "① 启动前先清理残留 MobileWork 实例并等待进程真正退出（最长 10s），"
            "清理陈旧 Electron 单实例锁；进程卡住不退出时放弃本轮拉起，避免多个"
            "无窗口实例互锁。② Windows 拉起改用 ShellExecute（explorer.exe 转交），"
            "与手工双击行为一致，移除 DETACHED_PROCESS/CREATE_NEW_PROCESS_GROUP，"
            "避免继承 PyInstaller 打包环境变量导致 Electron 卡在启动链。"
            "③ 重启不再固定 sleep 1s，改为轮询确认进程退出；④ 顺手修复 GUI 启动"
            "退出期 ValueError 噪音。新增 4 项看护回归测试（共 19 场景）。"
        ),
    },
    {
        "version": "1.6.4",
        "date": "2026-12-09",
        "changes": (
            "MobileWork 自动拉起/看护机制加固：① 看护探测端口与 mw_upstream 对齐，"
            "在固定 7820-7823 之外读取 model-proxy-port 端口文件的动态端口，修复"
            "客户端换端口后被误判「不可达→反复重启」（无法启动的表现之一）。"
            "② Ghost 卡死判定改为按 PID 归属（只认属于 MobileWork 进程的未响应"
            "窗口），避免把第三方程序的「未响应」误判为 MobileWork 卡死而误杀。"
            "③ 新增窗口状态诊断（_window_state），识别更新安装向导/登录页/无窗口/"
            "进程残留，等待就绪超时给出可操作提示；进程存在但无任何窗口时判定为"
            "失效并触发重启，修复 Electron 崩溃后仅剩子进程导致「永不拉起」。"
            "④ Popen 拉起加 cwd=exe 目录（Electron 依赖相对资源路径）。"
            "⑤ 修复 v1.6.3 端到端测试污染生产端口文件的问题。"
        ),
    },
    {
        "version": "1.6.3",
        "date": "2026-12-09",
        "changes": (
            "上游登录态失效(401/403)熔断器：基于 12-09 日志分析发现 10:01-10:44 "
            "出现 59,204 条 401 鉴权风暴（客户端会话失效后被高频重试放大，占当月"
            "日志 47%）。新增 circuit_breaker.py 经典断路器：连续 N 次(默认5) 401/"
            "403 → 熔断 OPEN，冷却期(默认60s)内快速失败返回 503(auth_circuit_open)"
            "且不写详细日志，防风暴刷爆磁盘；冷却结束半开探测(默认1个请求)，成功"
            "自动闭合、失败重新熔断；非鉴权错误(502/503)不计入触发。新增配置 "
            "circuit_breaker_enabled/threshold/cooldown/half_open_limit（已入 "
            "settings.json 白名单）；新增 test_circuit_breaker.py 12 项回归测试。"
        ),
    },
    {
        "version": "1.6.2",
        "date": "2026-12-09",
        "changes": (
            "修复 v1.6.1 配置未生效缺陷：detail_log_max_mb/detail_log_max_files/"
            "detail_log_max_field 此前仅加入 settings.json 白名单，未真正应用到"
            "日志模块。现 Settings 读取三项配置、服务启动（CLI/GUI 共用）调用 "
            "detail_log.configure() 落地，并新增回归测试验证配置文件值可生效；"
            "同时补上托盘「退出服务」路径的 detail_log.close()，避免句柄泄漏；"
            "修复 test_gui_settings.py 未跟上设置面板新增 host 参数的历史遗留问题。"
        ),
    },
    {
        "version": "1.6.1",
        "date": "2026-12-09",
        "changes": (
            "详细日志防膨胀：① 大小轮转——logs/YYYY-MM.log 单文件超 100MB（可配 "
            "detail_log_max_mb）自动轮转为 .1/.2…，只保留最近 5 个（可配 "
            "detail_log_max_files）最旧自动删除，杜绝无上限增长撑爆磁盘；"
            "② 大字段截断——messages/response 等超长字段（超 2000 字符，可配 "
            "detail_log_max_field）截断并附标记，避免单条记录巨大拖垮文件；"
            "③ 补上退出时关闭日志句柄（GUI on_close 与 CLI finally 均调用 "
            "detail_log.close()）。配置已入 settings.json 白名单。"
        ),
    },
    {
        "version": "1.6.0",
        "date": "2026-12-09",
        "changes": (
            "看护机制增强（参考 mobilework-relogin 自动化流程）：① 登录态金标准"
            "检测：探测 OIDC 心跳端点 gm/client/ping（自动发现 .env.demo.local "
            "的 OIDC_BASE_URL/CMCC_BASE，也支持显式配置覆盖），区分 valid/"
            "unauthed/unreachable 并记录观测——注意无凭据探测对正常登录端也返回"
            "401，故 unauthed 只记录不触发重启（避免误杀健康客户端）；② Ghost "
            "卡死识别：Windows 窗口枚举检测 MobileWork 主窗口未响应（Ghost）状态，"
            "进程存在但卡死时端口必不可达，现可自动 kill+launch 重启恢复；③ 重启"
            "轮次上限（默认 3 次）与冷却节流，防死循环弹进程，上游恢复后计数自动"
            "清零；④ 心跳不可达视为网络抖动不触发重启。新增配置 watch_restart_"
            "on_hung/watch_auth_check/watch_oidc_base/watch_max_restarts（已入 "
            "settings.json 白名单）。watchdog 回归测试扩展到 11 场景全通过。"
        ),
    },
    {
        "version": "1.5.5",
        "date": "2026-12-04",
        "changes": (
            "固化监听地址到配置文件：修复 launcher.py 在未传 --host 时强制注入"
            "『--host 127.0.0.1』导致 settings.json 中固化的 host 永不生效的缺陷。"
            "现 exe 双击启动（不带参数）时自动读取部署目录 settings.json 的 "
            "host 字段绑定（如 host=0.0.0.0 即局域网可访问），无需每次手动加"
            "参数；显式传入 --host 仍优先。新增 test_launcher_host.py 回归测试。"
        ),
    },
    {
        "version": "1.5.4",
        "date": "2026-12-04",
        "changes": (
            "两项改进：① 新增大模型调用详细日志：每次对话/补全请求的完整"
            "结构化上下文（请求体、消息、响应、模型、耗时、错误、usage）"
            "按月分文件落盘到 logs/YYYY-MM.log（NDJSON 追加，跨月自动切换），"
            "主界面仍只显示摘要行，不刷屏；② 监听地址可配置化：host 进入"
            "设置面板与 settings.json 白名单，选择 0.0.0.0 后局域网内其他"
            "机器可访问服务（此前 exe 默认仅监听 127.0.0.1）。"
        ),
    },
    {
        "version": "1.5.3",
        "date": "2026-12-03",
        "changes": (
            "撤回 v1.5.2 引入的主界面「↳ 提问 / ↳ 回复」对话日志行："
            "该功能会把每次对话的完整提问与回复正文写入主界面日志，"
            "单条动辄上千字符（尤其经本服务中转的 Agent 长对话），"
            "严重冲淡日志可读性。现主界面日志恢复为仅输出请求摘要行"
            "（如 POST /v1/chat/completions mw-auto/auto (1234ms)）；"
            "双击日志行仍可在详情窗口查看完整请求/响应结构。"
        ),
    },
    {
        "version": "1.5.2",
        "date": "2026-12-03",
        "changes": (
            "主界面日志窗口增加「与大模型的对话信息」：对话补全请求在原有"
            "请求摘要行后，额外输出「↳ 提问：…」与「↳ 回复：…」两行，"
            "直接可见用户提问与模型回复正文（非流式取整体、流式累计正文块）；"
            "新增 chat 日志级别与配色，双击仍可看完整详情。"
        ),
    },
    {
        "version": "1.5.1",
        "date": "2026-12-03",
        "changes": (
            "修复推理强度设置无效问题：用 REA 静态分析湛卢客户端 "
            "（agent-host.cjs / zl.exe / workbench）确认「推理强度」会转成 "
            "reasoning_effort / reasoningEffort / effort / thinking 系列字段；"
            "原 normalize_request 白名单未包含这些字段导致全部被丢弃，"
            "用户在湛卢调整推理强度不生效。现透传 reasoning_effort、"
            "reasoningEffort、effort、thinking、enable_thinking、"
            "thinking_budget、chat_template_args、reasoning_split 共 8 个"
            "推理/思考参数到上游。"
        ),
    },
    {
        "version": "1.5.0",
        "date": "2026-12-03",
        "changes": (
            "新增配置文件（settings.json）机制：配置读取优先级为 环境变量 > "
            "配置文件 > 内置默认值；新增 config.config_dir/config_path/"
            "save_config_file/invalidate_config_cache，仅持久化白名单键，"
            "写入采用临时文件原子替换；"
            "主界面新增「⚙ 设置」面板：可编辑 MobileWork 客户端路径"
            "（MOBILEWORK_EXE，含浏览/测试按钮与存在性检测）及看护开关、"
            "探测间隔、拉起冷却，保存写入 settings.json，支持「仅保存」与"
            "「保存并重启服务」；上游超时/端口/重试亦纳入配置读取。"
        ),
    },
    {
        "version": "1.4.0",
        "date": "2026-12-03",
        "changes": (
            "新增 MobileWork 进程看护（watchdog）：周期探测上游代理端口"
            "（默认 7820 候选组），端口不可达且 MobileWork.exe 进程不存在时自动拉起"
            "客户端并等待端口就绪；带冷却防抖与优雅降级（路径缺失/启动失败仅告警）；"
            "新增看护配置项：MW_WATCH_MOBILEWORK（默认开）、MOBILEWORK_EXE、"
            "MW_WATCH_INTERVAL、MW_WATCH_COOLDOWN；server.py 与 GUI 生命周期均接入看护；"
            "新增 test_watchdog.py 覆盖三类场景。"
        ),
    },
    {
        "version": "1.3.0",
        "date": "2026-11-30",
        "changes": (
            "Windows 托盘常驻 + 开机自启 + 打包 exe：关闭/最小化窗口隐藏到系统托盘"
            "（托盘右键：显示主界面 / 开机自启开关 / 退出服务）；主界面使用应用图标；"
            "新增 launcher.py 打包入口与 packaging.spec，可用 PyInstaller 生成单文件 exe；"
            "新增应用图标（assets/app.ico 等多尺寸）；HKCU Run 注册开机自启（默认 8788）。"
        ),
    },
    {
        "version": "1.2.0",
        "date": "2026-11-30",
        "changes": (
            "日志详情完善：服务端采集结构化请求上下文（请求头脱敏、请求体摘要、"
            "响应摘要、错误堆栈、耗时、状态码等），双击日志在唯一详情窗口按 8 个分区展示；"
            "修复双击重复弹出多个窗口的问题；主界面与详情窗口支持复制全部 HTTP 地址"
            "（对话补全/模型清单/健康检查等）与 curl 命令；新增 test_log_detail.py 回归测试。"
        ),
    },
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
