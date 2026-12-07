# 架构设计说明

`astrbot_plugin_antigravity_acp` 是一个纯 Python 实现的 AstrBot 标准插件。它通过本机安装的官方 Google Antigravity CLI（`agy acp`）以 ACP（Agent Client Protocol，JSON-RPC 2.0 over stdio）协议接入个人 Google Antigravity 订阅模型，同时在进程内提供轻量 HTTP MCP 桥接与权限沙箱治理。

---

## 1. 接入模式选择：自定义 Provider + `runner_type="local"`

在 AstrBot 中，消息处理管道默认通过 `InternalAgentSubStage`（`runner_type="local"`）驱动，依次完成会话读取、Persona 人格注入、生命周期事件钩子（`OnLLMRequestEvent` / `OnLLMResponseEvent`）以及历史记录持久化，随后调用已注册的 `Provider`。

本插件选择注册为自定义 `Provider` 适配器（`antigravity_acp`），而非替换整个 Agent Runner，从而保证：

- **无侵入扩展**：无需修改 AstrBot Core 或 Desktop 源码，以标准插件形态加载与热重载。
- **完整保留 AstrBot 能力**：人格管理（`PersonaManager`）、多轮会话持久化（`ConversationManager`）、上下文压缩、记忆与第三方 `@llm_tool` 生态均可正常工作。
- **单进程多会话复用**：在 `Provider` 内部维护常驻 ACP 子进程与会话池，按 `session_id` / `conversation_id` 映射并复用 ACP 会话。

---

## 2. 双 Harness 职责切分

插件将外层社交/人格编排保留在 AstrBot，将内层多步推理与工具循环交给 Antigravity ACP，形成 8 层职责边界：

| 层级 | 归属方 | 实现机制 |
| :--- | :--- | :--- |
| **L1. 通道接入与会话生命周期** | AstrBot | 由 AstrBot 管道与 `ConversationManager` 管理多平台消息路由、会话 `cid` 生命周期及历史落盘。 |
| **L2. 人格、记忆与动态上下文** | AstrBot（插件动静分离） | 静态人设（`Persona.prompt`、可选 `<identity_override>` 与预设对话）在 `session/new` 时通过 `_meta.antigravity.systemPrompt.append` 注入；每轮动态增量（当前时间、RAG 检索片段、记忆块等）经 `prompt_builder` 剥离后随当轮 `session/prompt` 传入，避免频繁重建会话。 |
| **L3. 多轮状态与上下文压缩** | 双端协同 | 连续对话复用同一 ACP `sessionId` 以利用服务端上下文缓存；当检测到 `/reset`、切换会话、轮数超限或 AstrBot 历史发生非追加式变更时，重建 ACP 会话并同步最新上下文。 |
| **L4. 内层推理与多步工具循环** | Antigravity ACP | 单轮 `session/prompt` 内部的 `Model → Tool → Model` 多步规划与调用由 ACP 原生驱动，直到 `stopReason == "end_turn"` 返回最终结果。 |
| **L5. 通用环境内置工具** | Antigravity ACP | 按配置开放 AGY 原生网页搜索（`search_web` / `read_url_content`）以及受工作区限制的文件与终端工具；启用原生搜索时自动过滤 AstrBot 侧重复的内置搜索/计算机工具。 |
| **L6. AstrBot `@llm_tool` 生态** | AstrBot 定义与执行（经 MCP 桥接） | 插件在同进程启动仅监听 `127.0.0.1` 的轻量 HTTP MCP 服务（`LocalHttpMcpBridge`），在 `session/new` 时注入 `mcpServers`，由 ACP 回调执行当前会话绑定的 AstrBot 工具。 |
| **L7. 权限审批与安全沙箱** | 插件配置统一接管 | 由 `PermissionGuard` 结合 `_meta.antigravity.disabledTools` 静态裁剪与 `session/request_permission` 运行时动态审批，实施工作区边界和命令前缀白名单控制。 |
| **L8. 多模态与流式输出** | 双端直通 | 输入侧转换文本与多模态内容块；输出侧将 `agent_thought_chunk` 与 `agent_message_chunk` 实时映射为流式 `LLMResponse`。 |

---

## 3. 核心模块结构

```text
astrbot_plugin_antigravity_acp/
├── main.py                      # AstrBot Star 插件入口、配置同步、/agy 管理指令
├── provider.py                  # 自定义 Provider 适配器 (antigravity_acp) 与流式响应封装
├── _conf_schema.json            # AstrBot WebUI 可视化配置 Schema
├── metadata.yaml                # AstrBot 插件元数据
└── agy_acp/
    ├── installer.py             # agy CLI 定位、独立 profile 参数与子进程环境变量构造
    ├── acp_client.py            # JSON-RPC 2.0 over stdio 客户端、流式通知与 stderr 诊断读取
    ├── session_manager.py       # 常驻子进程管理、认证状态探测、模型/思考档位同步与轮次调度
    ├── session_pool.py          # 活跃会话缓存与预热空闲会话池管理
    ├── prompt_builder.py        # System Prompt 动静分离与多模态消息块构造
    ├── permission_guard.py      # 工具裁剪策略与运行时权限审批守卫
    └── mcp_tool_bridge.py       # 进程内轻量 HTTP MCP Server（127.0.0.1）
```

---

## 4. 端到端交互时序

```mermaid
sequenceDiagram
    participant User as 用户 (WebChat / IM)
    participant Stage as InternalAgentSubStage<br/>(AstrBot Core)
    participant Prov as AntigravityACPProvider
    participant MCP as LocalHttpMcpBridge<br/>(127.0.0.1:port/mcp)
    participant Guard as PermissionGuard
    participant ACP as agy acp<br/>(常驻子进程)

    User->>Stage: 发送消息
    Stage->>Stage: 组装 Persona + RAG + 记忆 + ToolSet
    Stage->>Prov: text_chat_stream(prompt, session_id, contexts, system_prompt, func_tool)

    Prov->>MCP: 绑定当前会话活跃工具集与上下文

    alt 首次会话 / 重置 / 上下文压缩
        Prov->>Guard: 构建 disabledTools 与客户端能力声明
        Prov->>ACP: session/new (cwd, mcpServers, _meta.antigravity)
        ACP-->>Prov: 返回 acp_session_id 与初始 configOptions
        Prov->>ACP: session/set_config_option (按需顺序设置 model 与 thinking/thought_level)
    end

    Prov->>ACP: session/prompt (sessionId, prompt blocks)

    loop AGY 原生内层多步工具循环
        opt 1. 调用 AGY 内置工具
            ACP->>Guard: session/request_permission (toolCall)
            Guard-->>ACP: 校验沙箱与白名单 -> allow_once / reject_once
        end
        opt 2. 调用 AstrBot 插件工具 (@llm_tool)
            ACP->>MCP: HTTP POST /mcp (tools/call)
            MCP->>MCP: 在 AstrBot 内存态执行 FunctionTool
            MCP-->>ACP: 返回 MCP ToolResult
        end
        ACP-->>Prov: session/update (agent_thought_chunk / agent_message_chunk)
        Prov-->>Stage: yield LLMResponse(is_chunk=True)
        Stage-->>User: 实时流式输出
    end

    ACP-->>Prov: session/prompt Result (stopReason="end_turn")
    Prov-->>Stage: yield 最终汇总 LLMResponse(is_chunk=False)
    Stage->>Stage: 保存对话历史至 ConversationManager
```

---

## 5. 运行隔离与安全设计

- **Profile 隔离**：启动 `agy acp` 时自动附加 `--gemini-dir <插件数据目录>/profile --app-data-dir antigravity-cli`，将插件专用的 MCP 配置、会话状态与运行日志写入独立目录，不干扰用户日常使用 Antigravity CLI 的个人配置。
- **凭据不托管**：OAuth 登录凭据完全由官方 CLI 管理，插件不复制、迁移、修改或上传任何 token 文件。
- **默认最小权限**：默认关闭终端命令执行（`shell_execution_policy = "disabled"`），文件访问默认为工作区只读（`readonly_workspace`），本地 MCP 桥仅绑定回环地址 `127.0.0.1`。
- **热重载安全**：在适配器注册前与插件 `terminate()` 阶段主动清理注册表条目，避免 AstrBot 热重载产生重复注册冲突；运行时引用通过模块级 getter 动态解析，确保旧 Provider 实例在热重载后自动指向新运行时。
