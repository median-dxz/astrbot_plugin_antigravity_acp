<div align="center">

<img src="logo.png" alt="Antigravity ACP Adapter Logo" width="128" />

# Antigravity ACP Adapter

**通过本机官方 Google Antigravity CLI (`agy acp`) 接入个人订阅模型，提供 AstrBot + Antigravity 双 Harness 协同与本地 HTTP MCP 工具桥接。**

[![AstrBot Plugin](https://img.shields.io/badge/AstrBot-Plugin-7C3AED?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Protocol](https://img.shields.io/badge/Protocol-ACP%20%2B%20MCP-0EA5E9?style=flat-square)](docs/ARCHITECTURE.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E?style=flat-square)](LICENSE)

[核心特性](#-核心特性) · [快速开始](#-前置条件与安装) · [管理指令](#-管理指令) · [配置说明](#-配置说明) · [测试验证](#-测试验证) · [技术文档](#-技术文档) · [合规声明](#-合规与免责声明)

</div>

---

## 🌟 核心特性

- **官方 ACP 协议接入**：基于本机官方 Antigravity CLI（`agy acp`）以标准 ACP（JSON-RPC 2.0 over stdio）协议连接个人 Google Antigravity 订阅账号（`oauth-personal`），自动获取当前账号可用的模型列表。
- **无侵入标准插件**：无需修改 AstrBot Core / Desktop 源码，注册为自定义 `Provider` 适配器（`antigravity_acp`），保持 AstrBot `runner_type = "local"`，完整保留 Persona 人格管理、会话历史持久化与事件钩子。
- **动静分离人设注入**：在 `session/new` 时注入静态人格与可选 `<identity_override>`，将每轮动态增量（当前时间、RAG 检索片段、记忆上下文等）随当轮用户消息传入，避免频繁重建会话。
- **内循环 Tool Loop + 本地 HTTP MCP 桥**：
  - 由 Antigravity ACP 原生驱动单轮内的多步 `Model → Tool → Model` 推理与工具调用；
  - 插件在同进程内启动仅监听 `127.0.0.1` 的轻量 HTTP MCP 服务，将 AstrBot 生态中的 `@llm_tool` 插件工具桥接给模型调用；
  - 启用原生联网搜索时自动过滤重复的 AstrBot 内置搜索与计算机工具，避免冲突。
- **会话复用与压缩同步**：连续对话自动复用服务端 ACP Session；当 AstrBot 触发 `/reset`、切换会话或历史压缩时自动重建并同步上下文。
- **独立 Profile 隔离与权限沙箱**：自动使用插件独立 profile 目录（`--gemini-dir <插件数据目录>/profile`），不影响日常 CLI 使用；可在 AstrBot WebUI 中可视化配置工作区边界、文件访问策略与命令白名单。

---

## 🚀 前置条件与安装

### 1. 前置条件

- 已安装支持 `agy acp` 的 **Google Antigravity CLI**，且可执行文件位于系统 `PATH` 中（或在插件配置中填写完整路径）。
- 已拥有有效的 Google Antigravity 个人订阅账号，并可通过官方 OAuth 流程完成登录。
- Python >= 3.12（AstrBot 内置环境即可满足）。

### 2. 安装插件

- **方式一：通过 AstrBot 管理面板安装**  
  在 AstrBot WebUI 的「插件管理」中选择从仓库安装，填入本仓库地址：  
  `https://github.com/median-dxz/astrbot_plugin_antigravity_acp`
- **方式二：手动安装**  
  将本仓库克隆至 AstrBot 的 `data/plugins/astrbot_plugin_antigravity_acp` 目录后重载插件。

### 3. 首次使用

1. 插件加载后会自动注册 `antigravity_acp` Provider 适配器并通过 ACP 协议检测当前认证状态。
2. 如尚未登录，可在聊天中发送 `/agy login` 获取官方 OAuth 授权链接并完成登录。
3. 在 AstrBot 管理面板的「服务提供商」中选择 `antigravity_acp` 及所需模型即可开始对话。

---

## 🛠️ 管理指令

在聊天中向机器人发送以下指令（按 AstrBot 配置携带唤醒前缀或指令前缀）：

| 指令 | 说明 |
| :--- | :--- |
| `/agy status` | 查看 ACP 守护进程状态、订阅层级、MCP 桥端口、Profile 路径与沙箱策略 |
| `/agy models` | 连接 ACP 并列出当前账号可用模型与配置选项 |
| `/agy auth` | 通过常驻 ACP 协议检查当前登录与订阅状态 |
| `/agy login [--abort]` | 发起当前插件 profile 的官方 OAuth 登录（附加 `--abort` 可取消等待中的登录） |
| `/agy reload` | 平滑重启 ACP 守护进程并重新加载插件配置 |

---

## ⚙️ 配置说明

在 AstrBot 管理面板的「插件配置」中可可视化调整以下分组（定义见 [`_conf_schema.json`](_conf_schema.json)）：

### 1. 模型与推理配置 (`model_settings`)

- `default_thinking_effort`：请求未显式指定思考深度时的默认档位（`low` / `medium` / `high` / `max`，默认 `high`；`max` 会映射到模型支持的最高档）。
- `stream_thoughts`：是否在流式回复中转发思考过程（默认 `false`）。

### 2. 内置工具与安全沙箱 (`harness_permissions`)

- `enable_agy_web_search`：是否启用 AGY 原生 Google 搜索与网页读取（默认 `true`）。
- `enable_astrbot_mcp_bridge`：是否启用本地 HTTP MCP 桥接 AstrBot `@llm_tool` 工具（默认 `true`）。
- `workspace_root`：受控工作区根目录，用于限定文件与命令操作范围。
- `file_access_policy`：本地文件访问策略（`disabled` / `readonly_workspace` / `readwrite_workspace` / `unrestricted`，默认 `readonly_workspace`）。
- `shell_execution_policy`：终端命令执行策略（`disabled` / `allowlist_only` / `workspace_unrestricted`，默认 `disabled`）。
- `shell_command_allowlist`：当策略为 `allowlist_only` 时允许执行的命令前缀列表。
- `enable_subagents`：是否允许 AGY 派生内置子代理（默认 `false`）。

### 3. 人格覆盖与会话同步 (`persona_and_session`)

- `suppress_coding_persona`：注入 `<identity_override>` 优先遵循 AstrBot 人格（默认 `true`）。
- `max_session_turns_before_compact`：单个 ACP Session 的最大连续轮数（默认 `50`）。

### 4. 进程与网络环境 (`runtime_and_proxy`)

- `command`：Antigravity CLI 命令名或完整路径（默认 `agy`）。
- `args`：CLI 启动参数列表（默认 `["acp"]`；插件会自动追加独立 profile 参数）。
- `proxy_url`：可选 HTTP 代理地址（默认 `http://127.0.0.1:7890`，留空则不注入代理环境变量）。

---

## 🧪 测试验证

### 离线单元测试

不依赖网络、Google 账号或运行中的 AstrBot 实例，可直接使用 AstrBot 的 Python 环境或已安装依赖的环境运行：

```bash
python -m unittest discover -s tests -v
```

### 手动端到端验证

需要本机已安装并登录 `agy` CLI（如需代理可通过 `--proxy-url` 或环境变量 `AGY_PROXY_URL` 指定）：

```bash
# 1. 独立 ACP 握手与本地 MCP 工具调用冒烟测试
python -u tests/smoke_test_acp.py

# 2. 结合真实 AstrBot 环境的多轮对话与 MCP 集成测试
ASTRBOT_APP_ROOT=/path/to/AstrBot/backend/app python -u tests/manual_plugin_integration.py
```

---

## 📖 技术文档

- [架构设计说明](docs/ARCHITECTURE.md)：自定义 Provider 接入设计、双 Harness 职责边界与端到端交互时序。
- [日志与可观测性说明](docs/OBSERVABILITY.md)：日志分级、脱敏原则、关键耗时指标与常见故障排查。

---

## 🛡️ 合规与免责声明

1. **第三方独立项目**：本插件为社区独立开发的第三方 AstrBot 插件，与 AstrBot 官方团队以及 Google / Antigravity 官方无任何隶属、授权或背书关系。
2. **协议与凭据边界**：本插件仅调用用户本机已安装的官方 Antigravity CLI 提供的标准 ACP 接口，不绕过任何身份验证、配额限制或安全策略；所有 OAuth 凭据均由官方 CLI 本地管理，插件不收集、复制或向任何第三方服务器上传用户凭据与对话数据。
3. **合规使用责任**：使用者须自行遵守 [AstrBot 最终用户许可协议（EULA）](https://github.com/AstrBotDevs/AstrBot/blob/master/EULA.md)、Google 服务条款、Antigravity 订阅使用条款及所在司法管辖区的适用法律法规，不得将本插件用于违法、违规或滥用场景。
4. **沙箱与权限风险提示**：插件默认关闭终端命令执行并将文件访问限制为工作区只读。若您主动开启工作区写入、`unrestricted` 文件访问或命令执行权限，请充分评估本地环境安全风险并做好隔离。
5. **按“现状”提供**：本软件依据 MIT 协议按“现状（AS IS）”提供，不附带任何明示或暗示的担保。因使用本插件或外部 AI 服务导致的任何直接或间接损失、账号风险或法律责任，均由使用者自行承担。

---

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。
