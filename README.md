<div align="center">
<img src="logo.png" alt="Antigravity ACP Adapter Logo" width="128" />

# Antigravity ACP Adapter

**通过 Google 官方 Antigravity CLI 的 ACP 协议直连个人订阅模型 —— 极简轻量、无侵入的 AstrBot 与 Antigravity 双 Harness 协议桥接插件。**

<p align="right"><em>—— 为最伟大最可爱的大模型 Gemini 编写！</em></p>

[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.29.2%2C%3C5-7C3AED?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Protocol](https://img.shields.io/badge/Protocol-ACP%20%2B%20MCP-0EA5E9?style=flat-square)](docs/ARCHITECTURE.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E?style=flat-square)](LICENSE)

[核心特性](#-核心特性) · [能做什么](#-可以做什么与不会做什么) · [架构一览](#-轻量架构一览) · [快速开始](#-快速开始) · [管理指令](#-管理指令) · [配置说明](#-配置说明) · [技术文档](#-技术文档) · [更新日志](CHANGELOG.md) · [合规声明](#-合规与免责声明)

</div>

---

## 🌟 核心特性

- **🪶 极简零侵入接入**：纯 Python 标准 AstrBot 插件，不修改 AstrBot Core / Desktop 源码；注册为自定义 `Provider`（`Antigravity ACP` / `Google Antigravity (ACP)`）并保持 `runner_type = "local"`，完整保留 AstrBot 原生 Persona 人格、会话持久化与插件钩子。
- **🔌 直连官方 `agy acp` 协议**：直接复用本机已安装的 Google Antigravity CLI，通过标准 ACP（JSON-RPC 2.0 over stdio）接入个人订阅模型，无需外部中转服务、不托管或复制登录凭据。
- **🔗 轻量进程内 HTTP MCP 桥**：在插件同进程启动仅监听 `127.0.0.1` 的微型 HTTP MCP 端点，无缝把 AstrBot 定时任务、知识库与第三方 `@llm_tool` 生态工具暴露给 Antigravity 内循环调用；同时自动隔离冲突/不兼容的 Astrbot 侧工具。
- **⚡ 会话持久复用与长上下文保护**：通过 AstrBot 标准键值存储持久化会话映射，重启或重载后借助 ACP `session/resume` 续接对话；自动检测历史清空、删改或压缩等失同步场景并重建会话，超长历史自动摘要并按字节预算安全截断，兼顾响应速度与上下文完整性。
- **🔒 独立 Profile 与最小权限沙箱**：自动使用插件独立 `--gemini-dir` 目录，不干扰日常 CLI 配置；默认关闭命令执行、文件只读限定工作区，所有权限均可在 AstrBot WebUI 中直观开关。

## 📌 可以做什么与不会做什么

### ✅ 它可以做什么

- **直接添加 ACP 模型提供商**：在 AstrBot「服务提供商」里开箱即用添加 `Google Antigravity (ACP)`，直接添加模型。
- **单进程低开销，跨重启续接对话**：后台常驻单个 `agy acp` 进程，对话映射自动持久化；AstrBot 重启或插件热重载后直接恢复既有会话上下文，无需反复冷启动。
- **自动校验 CLI 兼容性**：连接时自动检测本机 `agy` 版本与协议能力；旧版本缺少会话恢复能力时自动降级运行并给出提醒，版本过低或不支持 ACP 时直接提示执行 `agy update`。
- **同时用上 AGY 原生能力 + AstrBot 工具生态**：一边享受 Antigravity 原生 Google 联网搜索与多步推理循环，一边通过极简本地 MCP 桥无缝调用 AstrBot 定时任务、知识库和第三方 `@llm_tool` 插件。
- **把权限交回给你掌控**：文件读写、终端命令、联网搜索、子代理全部做成 WebUI 可视化开关，默认最小权限运行。

### 🚫 它不会做什么

- **登录凭据由官方 CLI 保管**。无浏览器模式下插件将一次性授权码写入 CLI 标准输入。聊天平台和 AstrBot 可能保留消息记录，请仅在可信私聊中操作。
- **不会接管全套会话管理与人格系统**：聊天记录、会话切换、上下文压缩、人设与记忆依然完全由 AstrBot 原生接管，插件只做最薄的一层协议桥接。
- **不会修改 AstrBot 源码，也不会内置或偷偷下载二进制文件**：纯标准插件运行，直接调用你本机已安装的官方 Antigravity CLI。
- **不会默认开放本机写入或终端命令执行**：默认关闭 `run_command`、文件仅限工作区只读，绝不在未经授权的情况下触碰宿主环境。

## 🧩 轻量架构一览

插件只做最薄、最清晰的协议桥接，让两端各司其职：

```text
AstrBot (外层)                          Antigravity ACP (内层)
├─ 平台消息路由 & 会话历史               ├─ 官方个人订阅模型推理
├─ Persona 人格 & 记忆组装   ──ACP──▶   ├─ 原生多步 Model→Tool→Model 循环
└─ @llm_tool 业务插件生态   ◀──MCP──    └─ 受控工作区 & 原生联网搜索
           └─────── 进程内 127.0.0.1 HTTP MCP 桥 + PermissionGuard ───────┘
```

更详细的职责切分与交互时序见 [架构设计说明](docs/ARCHITECTURE.md)。

## 🚀 快速开始

### 1. 前置条件

- 已安装支持 `agy acp` 的 **Google Antigravity CLI**（建议 `>= 1.5.20` 以完整支持 `session/resume` 与 `session/close`，最低要求 `>= 1.5.0`；在系统 `PATH` 中，或在配置里指定完整路径）。
- 拥有有效的 Google Antigravity 个人订阅账号。
- AstrBot `>=4.29.2,<5`（Python `>=3.12`）。

### 2. 安装与启用

1. 在 AstrBot 管理面板的「插件管理」中从仓库安装：
   ```text
   https://github.com/median-dxz/astrbot_plugin_antigravity_acp
   ```
   （或直接克隆至 `data/plugins/astrbot_plugin_antigravity_acp` 后重载插件）
2. 在管理员私聊中发送 `/agy login`，在运行 AstrBot 的电脑上完成 Google 授权。Docker 或无桌面环境请使用 `/agy login --no-browser`。
3. 在 AstrBot「服务提供商」中选择 `Google Antigravity (ACP)`（类型 `Antigravity ACP`）与目标模型，即可开箱使用。

## 🛠️ 管理指令

> 以下管理指令均仅限 AstrBot 管理员执行。

| 指令 | 说明 |
| :--- | :--- |
| `/agy status` | 查看 ACP 运行状态、版本兼容性、订阅层级、MCP 端口、Profile 路径与会话统计 |
| `/agy models` | 拉取并列出当前账号可用模型与配置选项 |
| `/agy auth` | 检查当前 ACP 登录、订阅层级与版本兼容状态 |
| `/agy login [--no-browser \| --code <授权码> \| --abort]` | 发起 Google 登录，支持浏览器授权和无浏览器授权 |

### 登录方式

- **本机登录**：发送 `/agy login`，在运行 AstrBot 的电脑上通过自动打开的浏览器完成授权。
- **无浏览器登录**：管理员私聊发送 `/agy login --no-browser`，在手机或另一台电脑上打开链接完成授权，再回到原私聊发送 `/agy login --code <授权码>`。
- **取消登录**：发送 `/agy login --abort`。登录请求默认在 5 分钟后超时。

授权码提交进度和取消结果由最初的 `/agy login` 请求统一回复。`--code` 和 `--abort` 操作成功时不再单独回复。

Docker 部署请持久化插件数据目录，确保容器运行用户可读写其中的 `profile`。手动登录时请在同一容器中用相同用户执行 `agy --gemini_dir "<插件数据目录>/profile" login --no-browser`。全局参数使用下划线并放在 `login` 前。插件不会强制切换系统凭据库或文件存储模式。

## ⚙️ 配置说明

在 AstrBot WebUI「插件配置」中可视化调整（完整字段见 [`_conf_schema.json`](_conf_schema.json)）：

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `model_settings.default_thinking_effort` | `high` | 默认思考深度（`low` / `medium` / `high` / `max`） |
| `model_settings.stream_thoughts` | `false` | 是否在回复中流式转发思考过程 |
| `harness_permissions.enable_agy_web_search` | `true` | 开启 AGY 原生搜索 `search_web`（隐藏重复的搜索工具，保留网页正文提取工具） |
| `harness_permissions.enable_astrbot_mcp_bridge` | `true` | 开启本地 MCP 桥；建议在 AstrBot 侧关闭 Computer Use 与原生 Subagents 以避免冲突 |
| `harness_permissions.workspace_root` | `""` | 沙箱工作区根目录（留空默认使用插件数据目录下的 `workspace`） |
| `harness_permissions.file_access_policy` | `readonly_workspace` | 本地文件访问策略（`disabled` / `readonly_workspace` / `readwrite_workspace` / `unrestricted`） |
| `harness_permissions.shell_execution_policy` | `disabled` | 终端命令执行策略（`disabled` / `allowlist_only` / `workspace_unrestricted`） |
| `harness_permissions.enable_subagents` | `false` | 是否允许 AGY 派生原生子代理 |
| `persona_and_session.suppress_coding_persona` | `true` | 注入 `<identity_override>` 优先遵循 AstrBot 人格 |
| `runtime_and_proxy.command` / `args` | `agy` / `["acp"]` | CLI 启动命令与参数（自动附加独立 profile 目录） |
| `runtime_and_proxy.proxy_url` | `""` | 可选 HTTP 代理（默认留空禁用，如 `http://127.0.0.1:7890`） |

## 🧪 测试验证

```bash
# 离线单元测试（无需网络或运行中的 AstrBot）
python -m unittest discover -s tests -v

# 手动端到端冒烟测试（需已安装并登录 agy CLI）
python -u tests/smoke_test_acp.py

# 手动 AstrBot 多轮集成测试
ASTRBOT_APP_ROOT=/path/to/AstrBot/backend/app python -u tests/manual_plugin_integration.py
```

## 📖 技术文档

- [架构设计说明](docs/ARCHITECTURE.md)：自定义 Provider 接入、双 Harness 职责边界与端到端交互时序。
- [日志与可观测性说明](docs/OBSERVABILITY.md)：日志分级、脱敏边界、耗时指标与常见问题排查。
- [路线图](docs/ROADMAP.md)：未来演进规划。
- [更新日志](CHANGELOG.md)：各版本功能变更、规范适配与兼容性记录。

## 🛡️ 合规与免责声明

1. **第三方独立项目**：本插件为社区独立开发的第三方 AstrBot 插件，与 AstrBot 官方团队以及 Google / Antigravity 官方无任何隶属、授权或背书关系。
2. **协议与凭据边界**：仅调用本机官方 Antigravity CLI 提供的标准 ACP 接口，不绕过任何认证、配额或安全限制；OAuth 凭据由官方 CLI 本地管理，插件不收集、复制或上传任何凭据与对话数据。
3. **合规使用责任**：使用者须自行遵守 [AstrBot 最终用户许可协议（EULA）](https://github.com/AstrBotDevs/AstrBot/blob/master/EULA.md)、Google 服务条款、Antigravity 订阅条款及适用法律法规。
4. **权限风险提示**：默认关闭命令执行并限定工作区只读；如主动放宽写入或终端权限，请自行做好本地环境隔离。
5. **按“现状”提供**：本软件依据 MIT 协议按“现状（AS IS）”提供，不附带任何明示或暗示担保，使用风险由使用者自行承担。

---

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。
