# 架构设计说明

`astrbot_plugin_antigravity_acp` 是一个纯 Python 实现的 AstrBot 标准插件。它通过本机安装的官方 Google Antigravity CLI（`agy acp`）以 ACP（Agent Client Protocol，JSON-RPC 2.0 over stdio）协议接入个人 Google Antigravity 订阅模型，同时在进程内提供轻量 HTTP MCP 桥接与权限沙箱治理。

---

## 1. 接入模式选择：自定义 Provider + `runner_type="local"`

在 AstrBot 中，消息处理管道默认通过 `InternalAgentSubStage`（`runner_type="local"`）驱动，依次完成会话读取、Persona 人格注入、生命周期事件钩子（`OnLLMRequestEvent` / `OnLLMResponseEvent`）以及历史记录持久化，随后调用已注册的 `Provider`。

本插件选择注册为自定义 `Provider` 适配器（`antigravity_acp`），而非替换整个 Agent Runner，从而保证：

- **无侵入扩展**：无需修改 AstrBot Core 或 Desktop 源码，以标准插件形态加载与热重载。
- **完整保留 AstrBot 能力**：人格管理（`PersonaManager`）、多轮会话持久化（`ConversationManager`）、上下文压缩、记忆与第三方 `@llm_tool` 生态均可正常工作。
- **标准持久化与跨重启恢复**：通过 AstrBot `PluginKVStoreMixin` 持久化 `session_key -> acp_session_id` 映射，配合 ACP `session/resume` 在重启或热重载后无缝恢复多轮轨迹。

---

## 2. 双 Harness 职责切分

插件将外层社交/人格编排保留在 AstrBot，将内层多步推理与工具循环交给 Antigravity ACP，形成 8 层职责边界：

| 层级 | 归属方 | 实现机制 |
| :--- | :--- | :--- |
| **L1. 通道接入与会话生命周期** | AstrBot | 由 AstrBot 管道与 `ConversationManager` 管理多平台消息路由、会话 `cid` 生命周期及历史落盘。 |
| **L2. 人格、记忆与动态上下文** | AstrBot（插件动静分离） | 静态人设（`Persona.prompt`、可选 `<identity_override>`）在 `session/new` 时通过 `_meta.antigravity.systemPrompt.append` 注入（绝不塞入大段历史）；每轮动态增量（当前时间、RAG 检索片段、记忆块等）经 `prompt_builder` 剥离后随当轮 `session/prompt` 传入。 |
| **L3. 多轮状态与双端压缩协同** | 双端协同 | 正常递增对话复用或通过 `session/resume` 恢复同一 ACP 会话，压缩职责完全交由 AstrBot 与 AGY 原生 `AutoCompact` 各自管理；仅当新建/重建会话或无状态一次性请求需要注入超长历史时，由传输层按 `100 KB` 在同一会话内无损分块静默喂入。 |
| **L4. 内层推理与多步工具循环** | Antigravity ACP | 单轮 `session/prompt` 内部的 `Model → Tool → Model` 多步规划与调用由 ACP 原生驱动，直到 `stopReason == "end_turn"` 返回最终结果。 |
| **L5. 通用环境内置工具** | Antigravity ACP | 按配置开放 AGY 原生 Google 联网搜索（`search_web`）以及受工作区限制的文件与终端工具；启用原生搜索时仅按精确工具名去重 AstrBot 重复搜索工具，保留网页正文提取工具（如 `tavily_extract_web_page` 等）。 |
| **L6. AstrBot `@llm_tool` 生态** | AstrBot 定义与执行（经 MCP 桥接） | 插件在同进程启动仅监听 `127.0.0.1` 的轻量 HTTP MCP 服务（`LocalHttpMcpBridge`），在 `session/new` 与 `session/resume` 时同步最新端口的 `mcpServers`，并按安全/运行时边界过滤计算机工具与 4.30+ 原生子代理工具。 |
| **L7. 权限审批与安全沙箱** | 插件配置统一接管 | 由 `PermissionGuard` 结合 `_meta.antigravity.disabledTools` 静态裁剪与 `session/request_permission` 运行时动态审批，实施工作区边界和命令前缀白名单控制。 |
| **L8. 多模态与流式输出** | 双端直通 | 输入侧转换文本与多模态内容块（严格执行 128 KB UTF-8 预算守卫）；输出侧将 `agent_thought_chunk` 与 `agent_message_chunk` 实时映射为流式 `LLMResponse`。 |

---

## 3. 核心模块结构

```text
astrbot_plugin_antigravity_acp/
├── main.py                      # AstrBot Star 插件入口、KV 存储注入、/agy 管理指令
├── provider.py                  # 自定义 Provider 适配器 (antigravity_acp) 与异常映射
├── _conf_schema.json            # AstrBot WebUI 可视化配置 Schema
├── metadata.yaml                # AstrBot 插件元数据
└── agy_acp/
    ├── installer.py             # agy CLI 定位、独立 profile 参数与子进程环境变量构造
    ├── acp_client.py            # JSON-RPC 2.0 over stdio 客户端、流式通知与 stderr 诊断读取
    ├── session_manager.py       # 常驻进程、版本兼容校验、session/resume、无损分块喂入与清理
    ├── session_pool.py          # 活跃会话缓存、AstrBot KV 持久化绑定与历史同步校验
    ├── prompt_builder.py        # System Prompt 动静分离、UTF-8 预算预检截断与多模态块构造
    ├── permission_guard.py      # 工具裁剪策略与运行时权限审批守卫
    └── mcp_tool_bridge.py       # 进程内轻量 HTTP MCP Server（127.0.0.1）
```

---

## 4. 双端压缩协作与安全注入机制

### 4.1 跨进程 `session/resume` 与标准 KV 持久化
- 插件通过 `Star` 的 `PluginKVStoreMixin` 将 `session_key -> {acp_session_id, conversation_id, baseline_system_prompt, last_history_len, last_history_head_hash, last_history_tail_hash, turn_count}` 异步持久化到 AstrBot `preferences` 表。
- 进程重启或插件重载后，若历史校验同步且当前 `agy` 支持 `session/resume`，直接携带新启动的 `mcpServers` 地址恢复原会话，同时捕获返回的 `configOptions` 并立即重同步请求的模型与思考档位。
- 若服务端返回 `-32002`（轨迹不存在或归属不匹配），自动清理失效持久化记录并重建。

### 4.2 历史同步校验与 AGY `AutoCompact` × AstrBot `ContextManager` 协作
- **正常递增对话**：`conversation_id` 一致、`last_history_head_hash` 未变、`len(history) >= last_history_len` 且未发生最新轮回滚时，插件不再硬卡固定轮数踢出，而是持续复用/`resume` 同一 ACP 会话，由 AGY 原生缓存与 `AutoCompact` 自动处理长上下文。
- **失同步重建**：当 AstrBot 侧发生 `/clear`、删消息、分叉回退或触发 `LLMSummaryCompressor` 压缩导致 `head_hash` 改变或长度变短时，插件先通过 `session/close` + 清理插件独立 `profile` 下的会话文件删除旧对话，随后重建新会话。

### 4.3 无损分块喂入与 UTF-8 字节预算守卫
- 为避免在 `session/new` 的 `systemPrompt.append` 注入超长历史引发上游 429，历史上下文统一放在 `session/prompt` 的用户消息块中注入；同时针对 `agy` 单条用户消息约 ~192 KB 的截断上限，插件将单消息预算收口在 **128 KB UTF-8 bytes**（单块上限 **100 KB**）。
- 插件不再内置额外的临时会话预压缩逻辑：无论是持久会话重建还是 `is_ephemeral` 单次任务（含 AstrBot `LLMSummaryCompressor` 回调），只要历史超出单消息预算，均由传输层按 `100 KB`（最多保留最近 10 块）在同一 ACP 会话内依次静默喂入前置片段（不向 AstrBot 输出），最后一块连同真实用户提问一起正常流式回复。压缩职责完全归属 AstrBot 与 AGY 原生各自管理，消除双会话二次压缩套娃。

---

## 5. 端到端交互时序

```mermaid
sequenceDiagram
    participant User as 用户 (WebChat / IM)
    participant Stage as InternalAgentSubStage<br/>(AstrBot Core)
    participant Prov as AntigravityACPProvider
    participant KV as AstrBot KV Store<br/>(PluginKVStoreMixin)
    participant MCP as LocalHttpMcpBridge<br/>(127.0.0.1:port/mcp)
    participant ACP as agy acp<br/>(常驻子进程)

    User->>Stage: 发送消息
    Stage->>Stage: 组装 Persona + RAG + 记忆 + ToolSet
    Stage->>Prov: text_chat_stream(prompt, session_id, contexts, system_prompt, func_tool)

    Prov->>MCP: 绑定当前会话活跃工具集与上下文
    Prov->>KV: 读取持久化映射并校验历史同步

    alt 命中活跃会话且历史同步
        Prov->>ACP: 直接复用内存 sessionId
    else 重启后命中持久化且支持 session/resume
        Prov->>ACP: session/resume (sessionId, cwd, 新端口 mcpServers)
        ACP-->>Prov: 恢复轨迹并返回 configOptions
    else 首次会话 / 失同步重建 / resume 回退
        opt 存在旧会话
            Prov->>ACP: session/close + 清理插件 profile 旧轨迹文件
        end
        Prov->>ACP: session/new (静态 systemPrompt, mcpServers, disabledTools)
        ACP-->>Prov: 返回新 acp_session_id
    end

    Prov->>ACP: session/set_config_option (同步 model 与 thinking/thought_level)
    opt 新会话历史 > 100 KB / 超出单消息预算
        Prov->>ACP: 同会话静默分块 session/prompt (100 KB/块，内部消费不外泄)
    end
    Prov->>ACP: session/prompt (128 KB UTF-8 安全预检后的 prompt blocks)
    ACP-->>Prov: session/update (流式 chunk)
    Prov->>KV: 更新并持久化最新历史指纹与绑定记录
    Prov-->>Stage: yield 最终汇总 LLMResponse(is_chunk=False)
```

---

## 6. 版本兼容性与安全隔离设计

- **分级版本与能力检查**：`initialize` 握手时校验 `agentInfo.version` 与 `agentCapabilities.sessionCapabilities`：
  - 低于硬性基线（`< 1.5.0`）或不支持 `acp` 握手：抛出 `AcpIncompatibleVersionError` 严格拦截并提示执行 `agy update`。
  - 低于推荐版本（`< 1.5.20`）或缺少 `session/resume` / `session/close`：记录警告并在运行期自动降级为内存会话复用，不阻断正常对话。
- **Profile 隔离与凭据边界**：使用插件专属 `--gemini-dir <插件数据目录>/profile`，不干涉用户日常 CLI 目录；OAuth 凭据全程由官方 CLI 托管。
- **默认最小权限与安全清理**：默认关闭命令执行、文件只读限定工作区；临时任务（`is_ephemeral`）均每次独立建会并用完即关即删，清理文件时严格校验路径仅限插件 profile 目录内。

### 6.1 能力编排边界与 MCP 桥接工具过滤

使用 Antigravity ACP 时，**能力编排边界应优先由上游配置明确**，插件侧过滤仅作为最小兜底防线：

- **上游配置建议**：建议在 AstrBot 侧关闭 **Computer Use** 与 **原生 Subagents**（避免上游在 `on_llm_request` 之前注入与 AGY Harness 冲突或冗余的系统指令），仅开启真正需要经 MCP 桥接的业务能力（如定时任务、知识库、URL 网页正文提取工具及第三方 `@llm_tool` 插件）。
- **插件兜底过滤策略**（`agy_acp/mcp_tool_bridge.py` 中 `should_expose_astrbot_tool()` 按误判代价分类处理）：
  1. **计算机/沙箱工具（安全边界）**：导入 AstrBot 的 `computer_tools`（兼容 4.30+ `astr_agent_runtime.tools.computer_tools` 与 4.29 `core.tools.computer_tools`）并筛选真实 `FunctionTool` 子类做 `isinstance` 拦截，防止绕过插件自身的文件与 Shell 权限治理；在真实 AstrBot 环境下若两处模块均无法导入则直接报错（fail-closed），绝不静默放行。
  2. **AstrBot 4.30+ 原生子代理工具（运行时边界）**：这 6 个工具强依赖宿主私有 `AstrAgentContext._runtime`，经 Provider MCP 桥接调用必抛 `ValueError`，按其固定 `handler_module_path` 精确过滤，不误伤第三方同名工具（如 `send_message`）。
  3. **联网搜索去重（体验边界）**：开启 `enable_agy_web_search` 时仅按明确的 13 个内置搜索工具名过滤，不再按模块一刀切，从而稳定保留 `tavily_extract_web_page`、`firecrawl_extract_web_page`、`exa_get_contents`、`deepseek_fetch_web_page` 等网页正文提取工具。

---

## 7. 相关文档

- [ACP_PROTOCOL_NOTES.md](ACP_PROTOCOL_NOTES.md)：经过真实 `agy acp` 抓包与复现验证的协议细节及兼容边界记录。
- [OBSERVABILITY.md](OBSERVABILITY.md)：日志分级、脱敏边界与耗时排查说明。
