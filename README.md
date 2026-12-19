---
AIGC:
  Label: '1'
  ContentProducer: '中移九天人工智能科技（北京）有限公司'
  ProduceID: 'f3e32116-de33-429a-97cd-ce4738ba6f45'
  ReservedCode1: '1.0'
  ContentPropagator: '中移九天人工智能科技（北京）有限公司'
  PropagateID: 'c123a2a7-a2c6-4177-9752-65f3a5d8e2e7'
  ReservedCode2: ''
---
# MobileWork OpenAI 兼容 Web Services API

把**本机 MobileWork 客户端内置的大模型**，以 **OpenAI 协议兼容** 的 HTTP API 暴露出去，
供任何 OpenAI SDK、开源客户端或自有业务系统直接调用。

> 改写自 MCP 项目 `mobilework-llm-mcp` 的模型调用实现原理：保留其经实测验证的
> 端口动态发现、上游路由、SSE 解析与参数边界等核心判断，把对外协议由
> **MCP / JSON-RPC（stdio）** 改为 **REST + OpenAI 协议（HTTP）**。

- **零第三方依赖**：仅使用 Python 标准库
- **标准 OpenAI 协议**：`/v1/chat/completions`、`/v1/models`，支持 `stream=true`
- **可直接换 base_url**：现有 OpenAI SDK 代码改一个地址即可接入
- **默认只绑定回环地址**，可选 API Key 校验

---

## 一、快速开始

```powershell
cd D:\MobileWork\2026-11-26-17-19-41\mobilework-openai-api

python server.py --self-test      # 自检：配置 + 上游健康 + 模型清单
python server.py                  # 启动服务（默认 127.0.0.1:8788）
python server.py --port 8899      # 指定端口
```

启动后：

| 路由 | 方法 | 说明 |
| --- | --- | --- |
| `/v1/chat/completions` | POST | 对话补全（`stream=true` 为流式） |
| `/v1/models` | GET | 模型清单（OpenAI 格式） |
| `/v1/models/{id}` | GET | 单个模型详情 |
| `/v1/completions` | POST | 旧版文本补全（映射到 chat） |
| `/v1/embeddings` | POST | 明确返回不支持（上游无该能力） |
| `/health` | GET | 服务与上游健康检查 |

---

## 二、请求示例

### 2.1 Python（标准库）

```python
import json, urllib.request

body = {
    "model": "auto",
    "messages": [{"role": "user", "content": "你好"}],
    "max_tokens": 4000,
}
req = urllib.request.Request(
    "http://127.0.0.1:8788/v1/chat/completions",
    data=json.dumps(body).encode(),
    headers={"Content-Type": "application/json"},
)
with urllib.request.urlopen(req, timeout=300) as resp:
    print(json.load(resp)["choices"][0]["message"]["content"])
```

### 2.2 Python（openai SDK，仅换 base_url）

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8788/v1", api_key="not-needed")

resp = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)

# 流式
for chunk in client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "从1数到5"}],
    stream=True,
):
    delta = chunk.choices[0].delta
    if delta.content:
        print(delta.content, end="", flush=True)
```

### 2.3 PowerShell

```powershell
$body = @{ model="auto"; messages=@(@{role="user"; content="你好"}); max_tokens=2000 } |
        ConvertTo-Json -Depth 6 -Compress
Invoke-RestMethod -Uri "http://127.0.0.1:8788/v1/chat/completions" -Method POST `
    -Body $body -ContentType "application/json; charset=utf-8"
```

### 2.4 curl

```bash
curl http://127.0.0.1:8788/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"你好"}],"max_tokens":2000}'
```

---

## 三、模型选择

`model` 字段支持两种写法：

| 写法 | 含义 |
| --- | --- |
| `auto` | 使用默认 provider（`mw-auto`）自动路由 |
| `moma-dsv4-1-flash-vip/dsv4.1-flash-vip` | 显式指定 `provider/model` |

上游路由规则：`POST /p/<providerId>/chat/completions`。
`GET /v1/models` 会列出所有可用组合，同时提供 provider 默认模型的裸 id 别名。

---

## 四、实现原理（与原 MCP 项目的对应关系）

| 环节 | 原 MCP 项目 | 本项目 |
| --- | --- | --- |
| 对外协议 | MCP / JSON-RPC 2.0 over stdio | REST + OpenAI 协议 over HTTP |
| 传输层 | `server.py` stdio 循环 | `server.py` `ThreadingHTTPServer` |
| 协议层 | `rpc.py` JSON-RPC 消息类型 | `openai_protocol.py` OpenAI 请求/响应映射 |
| 业务层 | `tools.py` 5 个 MCP 工具 | 直接暴露 HTTP 路由（无需工具包装） |
| 接入层 | `mobilework_client.py` | `mw_upstream.py`（同一套端口发现与 SSE 解析） |
| 上游路由 | `POST /p/<providerId>/chat/completions` | 同（完全复用） |
| 端口发现 | 文件 → 环境变量 → 扫描回退 | 同（完全复用） |
| 判活方式 | 「能得到 HTTP 响应」为准 | 同（完全复用） |

**核心复用点（均来自实测结论）**：

1. 上游为 OpenAI 兼容接口，路径 `POST /p/<providerId>/chat/completions`（**无 `/v1`**）
2. 端口不固定，从 `%USERPROFILE%\.mobilework\model-proxy-port` 读取，带 4 级回退
3. 上游仅监听 `127.0.0.1`，不校验 apiKey
4. 判活不能看状态码（根路径返回 404），要看「是否有 HTTP 响应」
5. `temperature` 为开区间 `(0, 2)`，`max_tokens ∈ [1, 262144)`
6. 推理模型在 `reasoning` 字段消耗 token；流式响应**不发 `[DONE]`，靠连接关闭结束**
7. 工具调用闭环：`assistant(content=null, tool_calls)` + `role=tool` + `tool_call_id`

**相比 MCP 版本的增强**：

- 标准 OpenAI 协议，生态工具（SDK / 客户端 / 网关）可直接接入
- 可选 API Key 校验（`MW_API_KEYS` + `MW_REQUIRE_AUTH`）
- 请求体大小上限（默认 8 MB），防超大输入
- CORS 响应头，便于前端直连
- 统一 OpenAI 风格错误对象（`message` / `type` / `param` / `code`）
- 参数越界在本地拦截，避免无谓消耗算力

---

## 五、配置（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MW_API_HOST` | `127.0.0.1` | 绑定地址 |
| `MW_API_PORT` | `8788` | 监听端口 |
| `MW_API_KEYS` | 空 | 允许的令牌，逗号分隔 |
| `MW_REQUIRE_AUTH` | `false` | 是否强制校验令牌 |
| `MOBILEWORK_TIMEOUT` | `300` | 上游请求超时（秒） |
| `MOBILEWORK_PROXY_PORT` | 自动发现 | 显式指定上游端口 |
| `MW_UPSTREAM_MODE` | `native` | 上游来源：`native`=原生 MobileWork 客户端（7820 自动发现）；`host`=自建 MWProxyHost_v0.3.2（独立登录态） |
| `MW_HOST_PORT` | `7821` | 自建宿主模型代理端口（host 模式生效） |
| `MW_HOST_ADMIN_PORT` | `3031` | 自建宿主控制面端口（`/status` 探活，host 模式生效） |
| `MW_HOST_DATA_DIR` | `~/.mobilework-host` | 自建宿主数据目录（端口文件 / providers.jsonc 所在） |
| `MW_HOST_EXE` | `D:\MobileWork\mw-proxy-host\dist\MWProxyHost_v0.3.2.exe` | 自建宿主可执行文件（host 模式看护拉起/重启用） |
| `MOBILEWORK_HOME` | `%USERPROFILE%\.mobilework` | MobileWork 数据目录 |
| `MW_MAX_BODY_BYTES` | `8388608` | 请求体上限（字节） |
| `MW_MAX_TOKENS_CEILING` | `262144` | `max_tokens` 上限 |
| `MW_CORS_ALLOW_ORIGIN` | `*` | CORS 允许来源 |
| `MW_LOG_REQUESTS` | `true` | 是否打印访问日志 |

命令行参数（`--host` / `--port` / `--require-auth` / `--no-cors`）优先级高于环境变量。

### 上游来源切换（v1.7.0，GUI「设置」面板）

设置 →「上游来源（模型通道）」单选：

| 模式 | 说明 | 端口文件 / providers.jsonc | 看护 |
| --- | --- | --- | --- |
| 原生 MobileWork（默认） | 走本机 MobileWork 客户端内置模型代理 | `~/.mobilework/model-proxy-port`（回退 7820..7823） | 按「看护」设置自动拉起 MobileWork.exe |
| 自建 MWProxyHost_v0.3.2 | 走独立登录态的 MWProxyHost 宿主（不依赖原生客户端） | `<host_data_dir>/model-proxy-port`（默认 `~/.mobilework-host`，端口 7821） | 按「看护」设置自动拉起 MWProxyHost（透传 `--autostart --admin-port <adm> --data-dir <dir>`） |

宿主参数可在设置面板填写：宿主端口（默认 7821）、控制面端口（默认 3031，`/status` 探活）、宿主数据目录（默认 `~/.mobilework-host`）、宿主程序路径（`host_exe`）；
面板实时显示端口文件是否存在、providers.jsonc 是否齐全、宿主是否就绪及登录态。
保存写入 `settings.json`（`upstream_mode` / `host_port` / `host_admin_port` / `host_data_dir` / `host_exe`），
重启服务后生效。`/health` 返回 `upstream_mode` 与 `upstream.mode`，便于外部判断当前上游来源。

### 看护按目标客户端分派（v1.7.1）

同一套看护逻辑（`watchdog.MobileWorkWatcher`）通过 `target_kind` 区分两种客户端，切换上游来源不需要换一套看护：

| 环节 | native（默认） | host（自建 MWProxyHost） |
| --- | --- | --- |
| 目标进程 / exe | `MobileWork.exe`（`mobilework_exe`） | `MWProxyHost_v0.3.2.exe`（`host_exe`） |
| 候选端口 | `7820..7823` + 端口文件 | `host_port`（默认 7821）+ 宿主动态端口 |
| 拉起方式 | `explorer.exe <exe>`（与双击一致） | `ShellExecuteW` 原样透传 `--autostart --admin-port <adm> --data-dir <dir>` |
| 深度判活 | 直连 `probe_chat`（发真实 chat） | 宿主控制面 `POST /probe` |
| 窗口识别 | `Chrome_WidgetWin_*` + 标题含 MobileWork；无可见窗口 → 失效重启 | `--autostart` 时主窗口隐藏（托盘常驻），**进程存在即视为存活**，不因"无窗口"误重启 |
| 拉起前清理 | 残留进程 + `~/.mobilework/electron/lockfile` | 残留进程 + 宿主数据目录下的 `electron/lockfile` + 向控制面 `POST /shutdown` 清理孤儿 Node 核心 |
| 重启/冷却/上限 | 同一套（`watch_restart_on_hung` / `watch_cooldown` / `watch_max_restarts`） | 同一套 |

---

## 六、测试

四套测试，合计 **142 项断言**，全部通过：

| 测试 | 文件 | 依赖真实客户端 | 断言数 | 内容 |
| --- | --- | --- | --- | --- |
| 协议单元测试 | `tests/test_protocol.py` | 否 | 56 | 参数校验、协议映射、SSE 打包、模型清单 |
| 端到端测试 | `tests/test_e2e.py` | 否（Mock 上游） | 52 | HTTP 全链路、流式、错误码、路由 |
| 鉴权与限额 | `tests/test_auth.py` | 否 | 9 | API Key 校验、请求体上限 |
| 真实环境验证 | `tests/verify_live.py` | **是** | 25 | 真实模型对话、流式、函数调用 |

```powershell
python tests\test_protocol.py     # 单元测试
python tests\test_e2e.py          # 端到端（自动拉起 Mock 上游与被测服务）
python tests\test_auth.py         # 鉴权
python tests\verify_live.py       # 真实环境（需先启动 MobileWork 客户端）
```

**真实环境实测结果**（端口 7820，路由模型 `dsv4_910C`）：

- 非流式：2.5 秒返回，`finish=stop`，usage 完整
- 流式：17 个 chunk，正文正确拼接为 `12345`
- 函数调用：真实返回 `get_weather {"city": "北京"}`

---

## 七、目录结构

```
mobilework-openai-api/
├── server.py               主服务：HTTP 路由、鉴权、流式转发、入口
├── openai_protocol.py      OpenAI 协议映射：请求校验 / 响应构造 / SSE 打包
├── mw_upstream.py          上游客户端：端口发现 / 模型调用 / SSE 解析
├── config.py               配置：环境变量解析与安全默认值
├── version.py              版本控制：单一版本来源 + 变更历史
├── server_gui.py           独立 Windows GUI 服务端（日志 + 模型清单 + 系统托盘）
├── launcher.py             PyInstaller 打包入口（exe 默认 8788 + GUI + 托盘）
├── packaging.spec          打包配置（图标 / 资源嵌入 / 单文件）
├── assets/                 app.ico、tray_16/32.png、app_256.png（应用与托盘图标）
├── bench_concurrency.py    并发压测脚本（纯标准库）
├── test_gui_smoke.py       GUI 新功能冒烟测试
├── test_log_detail.py      结构化日志详情回归测试（含单窗口/2000 行裁剪）
├── concurrency-report.md   并发能力评估报告
├── .gitignore              排除日志 / 缓存 / 截图等运行产物
├── tests/
│   ├── mock_upstream.py    Mock 上游（11 种故障剧本）
│   ├── test_protocol.py    协议单元测试（56 项）
│   ├── test_e2e.py         端到端测试（52 项）
│   ├── test_auth.py        鉴权与限额测试（9 项）
│   └── verify_live.py      真实环境验证（25 项）
└── README.md
```

---

## 八、边界与合规

1. **依赖 MobileWork 客户端运行状态**：客户端未启动、未登录或模型通道不可用时，服务返回 503 或上游错误。
2. **仅限本机使用**：上游代理只监听 `127.0.0.1`；本服务默认也绑定回环地址。**不要**暴露到公网或多机共享——等同共享你本人的账号算力。
3. **算力计入当前登录账号**：通过本服务发起的调用消耗本机登录账号的算力积分。
4. **可能受客户端升级影响**：本项目基于对客户端本地接口的实测逆向，**非官方公开契约**；客户端升级后路径或字段变更需相应调整。
5. **API Key 是本地令牌**：`MW_API_KEYS` 只是本服务自己的准入令牌，不是上游凭证；上游不校验 apiKey。

> 涉及生产系统或对外服务时，建议先与平台接口人确认合规性。

> 本项目由 MobileWork AI 生成。

---

## 九、Windows GUI 控制台（gui.py）

提供图形化管理台，把服务与测试的**全部工作日志实时显示在界面上**。

```powershell
python gui.py                                  # 启动 GUI（默认端口 8788）
python gui.py --port 8899 --autostart          # 启动后自动拉起服务
python gui.py --autostart --autotest           # 启动后自动跑全部功能测试
python gui.py --logfile ui.log --export-state state.txt   # 日志与界面状态落盘
```

### 界面构成

| 区域 | 内容 |
| --- | --- |
| 服务控制 | 启动服务 / 停止服务 / 健康检查 |
| 测试控制 | 运行全部功能测试 / 快速冒烟测试 |
| 日志控制 | 清空日志 / 保存日志 |
| 状态行 | 服务地址与运行状态、测试通过/失败统计、日志条数 |
| 进度条 | 测试用例执行进度 |
| 工作日志 | 服务进程输出 + 测试过程，实时滚动、分级着色 |

### 日志分级着色

| 级别 | 颜色 | 含义 |
| --- | --- | --- |
| `[UI]` | 紫 | 界面操作 |
| `[服务]` | 蓝 | 服务生命周期 |
| `[服务输出]` | 灰 | 服务进程原始 stdout |
| `[测试]` STEP | 亮蓝 | 用例开始 |
| `[测试]` ✓ | 绿 | 断言通过 |
| `[测试]` ✗ | 红 | 断言失败或异常 |
| `[健康]` | 绿/红 | 健康检查结果 |

### GUI 内置的 16 项功能测试

健康检查、模型清单、单模型详情、未知模型 404、非流式对话、流式对话（SSE）、
函数调用、旧版补全、参数校验（空 messages / temperature 越界 / max_tokens 越界）、
错误处理（坏 JSON / 未知 provider）、路由（embeddings 不支持 / 未知路径 404）、CORS 预检。

### 设计要点

- **线程安全**：后台线程只往队列投递事件，UI 线程用 `after()` 轮询消费（tkinter 非线程安全）；
- **进程输出接管**：由 GUI 启动的服务，其 stdout/stderr 被逐行实时读入日志区；
- **外部服务兼容**：若端口上已有服务在运行，自动探测并直接使用，不重复启动；
- **轻量探活**：使用 `/ready`（不触发上游调用）判断就绪，避免 `/health` 的真实模型探测拖慢启动；
- **断连降噪**：服务端抑制客户端主动断连的堆栈刷屏。

### 实测结果（GUI 界面显示）

```
服务：运行中 http://127.0.0.1:8899
测试：通过 16 项 / 失败 0 项
日志 117 条
进度条=100%
```

关键用例实测：健康检查 3.9s（上游端口 7820，路由模型 dsv4_910C）、
非流式对话 3.1s、流式对话 59.6s（690 个分块，正文 `1 2 3 4 5`）、
函数调用 4.5s（真实返回 `get_weather {"city": "北京"}`）。

---

## 十、新增端点：/ready

| 端点 | 用途 | 是否触发上游调用 |
| --- | --- | --- |
| `/ready` | 轻量就绪探针（启动探活、负载均衡） | 否，毫秒级返回 |
| `/health` | 完整健康检查（含上游真实探测） | 是，耗时数秒 |

> 本项目由 MobileWork AI 生成。
> MobileWork AI生成

---

## 十一、独立 GUI 服务端（server_gui.py）

服务端现在是一个**可独立运行的 Windows GUI 应用程序**：界面即服务端主界面，
实时显示全部工作日志，并可视化展示所有可用大模型。

```powershell
python server_gui.py                        # 独立启动 GUI 服务端
python server_gui.py --port 8788 --logfile server.log
python server.py --gui --port 8788          # 等价入口
```

> 与命令行模式（`python server.py`）的区别：命令行模式只写 stderr；
> GUI 模式把日志接入界面面板，并展示模型清单。

### 界面结构（2 个标签页）

| 标签页 | 内容 |
| --- | --- |
| **模型清单** | 服务商汇总表 + 全部模型明细表 + 模型名称一览（可复制） |
| **工作日志** | 全部服务输出：启动横幅、每个 HTTP 请求、上游调用、错误堆栈，实时滚动 |

操作条：▶ 启动服务 / ■ 停止服务 / ⬤ 健康检查 / ⟳ 刷新模型 / 清空日志 / 保存日志

状态行：服务地址与运行状态、`请求 N · 错误 N · 日志 N` 实时计数。

### 模型清单展示内容

**服务商汇总**：服务商 ID、显示名称、模型数、默认模型、上游地址

**全部模型明细**（每行一个模型）：
- 模型 ID（可直接用于 `model` 参数，如 `moma-dsv4-flash-hn/dsv4-flash-hn`）
- 模型名称（显示名，如 `DeepSeek-V4-Flash-HN`）
- 所属服务商、上下文窗口、输出上限、输入模态、是否默认

**模型名称一览**：裸模型名列表，可一键「复制全部模型名」。

### 实测结果（界面显示）

```
模型清单已加载：5 个服务商 / 5 个模型 / 10 条可调用条目
  mw-auto（智能推荐）: auto
  moma-coding-auto（MOMA系列）: moma/coding-auto
  moma-dsv4-1-flash-vip（MOMA系列）: dsv4.1-flash-vip
  moma-vip-dsv4-flash（MOMA系列）: moma-vip-dsv4-flash
  moma-dsv4-flash-hn（MOMA系列）: dsv4-flash-hn
```

| 模型 ID | 名称 | 上下文 | 输出上限 | 模态 |
| --- | --- | --- | --- | --- |
| `mw-auto/auto` | 自动 | 389120 | 65536 | text |
| `moma-coding-auto/moma/coding-auto` | auto | 196608 | 32768 | text |
| `moma-dsv4-1-flash-vip/dsv4.1-flash-vip` | dsv4.1-flash-vip | 389120 | 65536 | text, image |
| `moma-vip-dsv4-flash/moma-vip-dsv4-flash` | dsv4-flash-vip | 389120 | 65536 | text |
| `moma-dsv4-flash-hn/dsv4-flash-hn` | DeepSeek-V4-Flash-HN | 327680 | 65536 | text |

### 新增端点：/v1/models/catalog

```
GET /v1/models/catalog
```

返回按服务商分组的完整模型总览（供 GUI 与第三方工具消费）：

```json
{
  "object": "catalog",
  "provider_count": 5,
  "model_count": 5,
  "entry_count": 10,
  "groups": [
    {
      "provider_id": "moma-dsv4-flash-hn",
      "provider_name": "MOMA系列",
      "default_model": "dsv4-flash-hn",
      "models": [
        {"id": "dsv4-flash-hn", "full_id": "moma-dsv4-flash-hn/dsv4-flash-hn",
         "display_name": "DeepSeek-V4-Flash-HN", "context": 327680,
         "output_limit": 65536, "input_modalities": ["text"], "is_default": true}
      ]
    }
  ],
  "entries": [...]
}
```

### 重要修复：模型清单曾只返回 1 个模型

原实现读取配置的 `providers` 键，而实际配置文件（`providers.jsonc`）使用的是
opencode 格式的 **`provider`** 顶层键，导致只回退到内置的单个 `mw-auto/auto`。

现已兼容两种格式：
- `{ "provider": { "<id>": {...} } }` —— opencode 配置格式（实测格式）
- `{ "providers": [ {...} ] }` —— 原数组格式

同时解析并携带模型的 `limit.context` / `limit.output` / `modalities` 等详情。

---

## 十二、与客户端的分工

| | 服务端（server.py --gui / server_gui.py） | 客户端（mobilework-client/gui.py） |
| --- | --- | --- |
| 定位 | 独立应用程序，提供 OpenAI 兼容 API | 独立应用程序，提供对话与任务管理界面 |
| 进程 | 独立常驻，**不随客户端关闭而退出** | 独立运行 |
| 启动职责 | 自行启动 HTTP 服务 | **只连接，不启动服务端** |
| 界面重点 | 全部服务日志 + 模型清单 | 多会话对话 + 记忆 + 定时任务 |

> 本项目由 MobileWork AI 生成。
> MobileWork AI生成

---

## 十三、重要修复：裸模型名无法调用

### 现象

客户端只能选用 `auto`，选择其他模型一律失败。

### 排查结果

用脚本逐个调用 `/v1/models` 返回的全部 10 个 ID，结果如下：

| 模型 ID | 修复前 | 错误信息 |
| --- | --- | --- |
| `mw-auto/auto` | ✅ OK | — |
| `auto` | ✅ OK | — |
| `moma-coding-auto/moma/coding-auto` | ✅ OK | — |
| `moma/coding-auto` | ❌ 502 | `model provider 'moma' not registered in signing proxy` |
| `moma-dsv4-1-flash-vip/dsv4.1-flash-vip` | ✅ OK | — |
| `dsv4.1-flash-vip` | ❌ 400 | `auto model request must use model 'auto'` |
| `moma-vip-dsv4-flash/moma-vip-dsv4-flash` | ✅ OK | — |
| `moma-vip-dsv4-flash` | ❌ 400 | `auto model request must use model 'auto'` |
| `moma-dsv4-flash-hn/dsv4-flash-hn` | ✅ OK | — |
| `dsv4-flash-hn` | ❌ 400 | `auto model request must use model 'auto'` |

**服务端本身是正常的**——带 provider 前缀的完整 ID 全部成功。失败的 4 个都是**裸模型名**。

### 根因（两个独立缺陷）

**根因一：裸模型名被丢给默认 provider**

`split_model()` 对不含斜杠的名字一律返回 `("mw-auto", <名字>)`。
但上游的 `mw-auto` 路由是**自动路由入口，只接受 `model="auto"`**，
传其他值直接返回 400 `auto model request must use model 'auto'`。

**根因二：模型 ID 本身含斜杠时被误拆**

`moma-coding-auto` 这个服务商下的模型 ID 是 **`moma/coding-auto`**（名字自带斜杠）。
`"moma/coding-auto".partition("/")` 得到 `provider="moma", model="coding-auto"`，
而 `moma` 不是已注册 provider，上游返回 502。

### 修复方案

把 `split_model()` 改为**清单感知**（catalog-aware）：请求到来时先加载服务商清单，
按优先级精确匹配，而不是盲目按斜杠切分。

```
1. 完整 ID 精确匹配        "provider/model" 与清单条目逐字比对
2. 裸模型名匹配            "dsv4-flash-hn" → 反查所属 provider
3. 已注册 provider 前缀透传 保留自定义 provider 的扩展能力
4. 字符串切分（兼容回退）    providers=None 时保持原有行为
```

关键点：第 2 步用**整体比较**而非切分，因此 `moma/coding-auto` 能被正确识别为
`moma-coding-auto` 服务商下的模型，而不是被拆成 provider `moma`。

`providers` 参数为可选，缺省时退化为原行为，因此既有测试与调用方不受影响。

### 修复后实测

```
[1] 逐个调用：成功 10，失败 0
[2] 流式调用：全部模型正常（含 dsv4-flash-hn、moma/coding-auto 等）
[3] 旧版 /v1/completions：正常
[4] 客户端 ApiClient：全部模型返回 OK
```

客户端侧实测（`mobilework-client/docs/verify_all_models.py`）：

```
服务端返回 10 个 ID（完整 6，裸名 4）
[1] 客户端指定各模型进行对话    成功 10/10
[2] 各模型 + 流式              全部 OK
[3] 各模型 + 多轮上下文         上下文生效
[4] 各模型 + 长期记忆注入        注入 1 条，命中暗号=True
```

### 新增回归测试

`tests/test_protocol.py` 新增 `test_split_model_catalog_aware()`（9 项断言），
覆盖完整 ID、裸名反查、含斜杠模型名、auto 不变、无清单兼容回退等场景。
协议测试由 56 项增至 65 项。

---

## 十四、GUI 增强（日志时间戳 / 行数上限 / 双击详情 / 右键复制）

### 日志面板增强

- **时间戳含日期**：日志行前缀由 `HH:MM:SS` 升级为 `YYYY-MM-DD HH:MM:SS`；
- **行数上限 2000**：面板最多保留 2000 行，超出自动删除**最旧**行（`_trim_log_lines`）；
- **事件队列容量上限 5000**：GUI 主线程忙碌时丢弃最旧事件（`Bus.MAX_QUEUE`），防止生产者阻塞与内存膨胀；
- **双击查看完整详情**：双击日志正文任意行，弹出 `Toplevel` 窗口，显示该行完整内容 + 「复制内容」按钮。

### 模型清单右键复制

| 区域 | 右键菜单项 |
| --- | --- |
| 服务商汇总表 | 复制上游地址（IP）/ 服务商 ID / 默认模型 |
| 模型明细表 | 复制模型 ID / 模型名称 / 所属服务商 / 整行（Tab 分隔） |
| 模型名称一览 | 复制模型名称 / 复制全部模型名 |

### 日志新增模型名

服务端日志行携带**模型信息**（来自请求体 `model` 解析 + 上游路由结果）：

```
POST /v1/chat/completions model=mw-auto/auto → dsv4_910C (5208ms)
```

非流式请求在响应后追加上游真实路由模型（`model` 响应字段）；流式请求显示请求时解析的模型。

---

## 十五、并发能力评估

完整报告见：`concurrency-report.md`（实测数据 + 分层分析 + 优化建议）。

**结论速览**：
- HTTP 层（ThreadingHTTPServer）：实测 100 并发 100% 成功，**延迟可用拐点 ≈ 20 并发**（p95 < 1s）；
- 限制因素：Python GIL + 每请求一线程 + 每次 `discover_endpoint` 重复探测上游端口；
- 真实对话：上游模型通道**会话级串行**，并发提升无吞吐收益，**建议业务并发 ≤ 8**；
- 复现：`python bench_concurrency.py`（见报告第六节）。

---

## 十六、版本控制

### 版本信息

当前版本：**v1.3.0**（构建 2026-11-30，stage=stable）

| 位置 | 显示方式 |
| --- | --- |
| 主界面标题栏 | 蓝色徽标 `v1.3.0`（**可点击**，弹出版本详情与变更历史） |
| 窗口标题 | `MobileWork OpenAI 兼容服务 v1.3.0 —— 服务端` |
| 启动日志 | `mobilework-openai-api v1.3.0（构建 2026-11-30）已启动` |
| 自检输出 | `服务：mobilework-openai-api v1.3.0（构建 2026-11-30）` |
| HTTP API | `GET /version` 返回完整版本信息 |

### GET /version

```json
{
  "server": "mobilework-openai-api",
  "version": "1.3.0",
  "full_version": "1.3.0",
  "stage": "stable",
  "build_date": "2026-11-30",
  "history": [
    {"version": "1.3.0", "date": "2026-11-30", "changes": "..."},
    {"version": "1.2.0", "date": "2026-11-30", "changes": "..."},
    {"version": "1.1.0", "date": "2026-11-30", "changes": "..."},
    {"version": "1.0.0", "date": "2026-11-27", "changes": "..."}
  ]
}
```

### 版本管理方式

- **单一版本来源**：`version.py` 中的 `__version__` / `BUILD_DATE` / `STAGE` / `HISTORY`；
- 发布新版本只需修改 `version.py`：更新 `__version__` 并在 `HISTORY` 顶部追加变更记录；
- `server.py` / `server_gui.py` / HTTP 端点全部从 `version.py` 读取，避免版本号散落；
- `full_version()` 在 stage 为 dev/alpha/beta 时追加后缀（如 `1.2.0-dev`），stable 不加。

---

## 十八、Windows 托盘常驻与打包 exe（v1.3.0）

### 系统托盘行为

GUI 服务端默认**常驻系统托盘**（`pystray`）：

| 交互 | 行为 |
| --- | --- |
| 点击窗口 **×（关闭）** | **隐藏**到托盘（服务继续运行） |
| **最小化**窗口 | 隐藏到托盘 |
| 托盘**左键双击**图标 | 显示主界面 |
| 托盘**右键**菜单 | ① 显示主界面（默认项，双击等效）② 开机自启（勾选=开）③ 退出服务 |

> 无 `pystray` 或托盘初始化失败时自动降级：关闭窗口 = 真正退出（保持旧行为）。

### 开机自动启动

托盘菜单「开机自启」项写入 **HKCU\Software\Microsoft\Windows\CurrentVersion\Run**
（键名 `MobileWorkOpenAIAPI`），无需管理员权限、仅对当前用户生效；
注册的启动命令默认指向 **port 8788，GUI 托盘模式**。

### 打包 exe

依赖（已装到 D 盘虚拟环境 `D:/MobileWork/2026-11-26-17-19-41/_pack_env/`）：
`pyinstaller`、`pystray`、`pillow`。

```bash
# 一键打包（输出 dist/mobilework-openai-api.exe，单文件，无控制台）
D:/MobileWork/2026-11-26-17-19-41/_pack_env/Scripts/pyinstaller.exe packaging.spec --noconfirm
```

打包产物特点：

- **单文件** `mobilework-openai-api.exe`（约 16.4 MB，内置 Python 3.11 + 依赖，免安装）；
- 双击默认启动 **8788 端口** + GUI + 托盘，日志写到 exe 同级 `logs/server_gui.log`；
- 支持参数：`--port 8789` 指定端口、`--logfile <path>` 指定日志、`--require-auth` 启用鉴权；
- **应用图标**：`assets/app.ico`（多尺寸，exe 与窗口共用）、`tray_16/32.png`（托盘）；
- 图标资源在打包时通过 `spec` 的 `datas` 嵌入，运行时经 `_resource_path()` 从
  `sys._MEIPASS` 解包目录读取，不依赖源码相对路径。

> 已部署实例：`D:/MobileWork/mobilework-openai-api-service/mobilework-openai-api.exe`
> （稳定路径，注册表自启项即指向它）。

---

## 十七、日志详情与地址复制（v1.2.0）

### 改进前的问题

旧版双击日志行只把**同一行紧凑文本**再显示一遍，且每次双击都会新建一个窗口，
既没有细节，又会堆叠出多个窗口。

### 服务端：结构化请求上下文

`server.log()` 新增可选 `detail` 参数（旧版两参数 sink 仍兼容）。每个 HTTP 请求
由 `Handler` 采集独立上下文，随日志事件一起送入 GUI：

| 类别 | 字段 |
| --- | --- |
| 概览 | 方法、路径、查询串、完整 URL、客户端地址、开始/结束时间、耗时、HTTP 状态码、绑定地址、服务版本 |
| 请求 | 请求头（`Authorization` / `X-API-Key` / `Cookie` **自动脱敏**）、请求体字节数、`model` / `stream` / `temperature` / `max_tokens`、`messages` 逐条内容与角色、工具函数列表、原始请求 JSON |
| 响应 | 响应体大小、SSE 分块数、`id` / `model` / `finish_reason` / `usage`、回复内容、思维链、原始响应 JSON |
| 错误 | 异常类型、消息、HTTP 状态、错误码、完整调用堆栈 |
| 环境 | 上游端口文件、鉴权开关、CORS、累计请求/错误数、全部 HTTP 地址 |

上下文保存在 **Handler 实例**上（每个连接一个实例），并在 `handle_one_request()`
每次请求前清空，因此 keep-alive 复用连接或多线程并发都不会串扰。

### GUI：唯一详情窗口 + 分区渲染

- **始终只有一个详情窗口**：`_show_log_detail()` 复用同一个 `Toplevel`，
  重复双击只刷新内容、更新标题并置顶，不再新建窗口；关闭后引用置空，下次再建。
- **8 个分区**：① 日志原文（完整未截断）② 请求概览 ③ 请求头（脱敏）
  ④ 请求体 ⑤ 响应 ⑥ 错误详情 ⑦ 服务与地址 ⑧ 操作提示，按颜色区分字段。
- **普通运行日志也有细节**：启动横幅、界面操作、模型加载等无请求上下文的日志，
  会展示原文、级别、记录时间与当前服务环境和全部地址。
- **行数对齐**：一条事件严格对应面板一行（正文内换行转义为 `\n`，原文保留在记录中）；
  2000 行裁剪时详情记录用 `deque` 同步弹出，双击行号与记录严格对应。

### HTTP 地址复制

| 入口 | 可复制内容 |
| --- | --- |
| 主界面操作条「⧉ 复制对话补全地址」 | `/v1/chat/completions` 完整地址 |
| 地址栏**左键** | 直接复制对话补全地址 |
| 地址栏**右键**菜单 | 对话补全 / 模型清单 / 模型总览 / 健康检查 / 版本信息 / `base_url` |
| 详情窗口按钮 | 复制全部详情、日志原文、对话补全地址、`curl` 示例命令 |

所有地址按当前绑定的 host/port 动态生成，改端口后无需手工调整。

### 回归测试

```bash
python test_log_detail.py
```

覆盖：真实 HTTP 请求的结构化字段完整性、非法 JSON / 参数越界 / 404 的错误详情、
敏感头脱敏、事件队列传递、2000 行裁剪与序号对齐、8 分区渲染、地址与 curl 生成；
在含 tkinter 的 Python 环境下还会验证「连续双击始终复用一个窗口」。

（README 其余章节为历史记录，按需查阅。）
