# Changelog

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/) 规范记录重要变更。

## [0.2.2] - 2026-12-20

### 修复

- **修复 AGY 1.6.1 本地 MCP 工具调用被误判为 Shell 命令的问题**：适配 AGY 1.6.1 实际权限请求结构（`kind == "execute"` + `rawInput.ServerName` / `ToolName` / `Arguments`）及带 8 位十六进制后缀的服务器名称（如 `astrbot_tools_efbc66ac`），不再误拒 Tavily 网页读取、定时任务、知识库与第三方 `@llm_tool` 调用。
- **修复权限拒绝后静默空回复与会话污染**：记录单轮权限拒绝结果；当模型未产生有效正文且非用户主动取消时，向用户返回脱敏后的明确权限提示（`LLMResponse(role="err")`），并失效清理当前 ACP 会话（含已复用会话），防止脏轮次导致下一轮历史失同步。
- **修复 AstrBot 4.30+ MCP 工具执行兼容性**：新增双版本导入解析，兼容 AstrBot 4.30+ 迁移后的 `astrbot.core.astr_agent_runtime.tool_executor.FunctionToolExecutor` 与 `astrbot.api.agents`，同时保持对 4.29.x 的向后兼容。
- **修复 MCP 桥接工具过滤边界与误杀问题**：
  - 联网搜索去重改为按 13 个明确搜索工具名过滤（补齐 `web_search_firecrawl`），不再按模块前缀误过滤 `tavily_extract_web_page`、`firecrawl_extract_web_page`、`exa_get_contents`、`deepseek_fetch_web_page` 等 URL 正文提取工具；
  - 过滤 AstrBot 4.30+ 强依赖私有 `_runtime` 的原生子代理工具（不误伤第三方同名工具）；
  - 计算机/沙箱工具改用真实 `FunctionTool` 子类 `isinstance` 严格拦截（兼容 4.29 与 4.30+ 路径，真实 AstrBot 环境下路径缺失时 fail-closed 报错）。

### 变更

- **收紧权限守卫分类与选项回退逻辑**：明确结构化 Shell 命令键与 `kind == "execute"` 的分类优先级，移除缺乏协议证据的 `_meta.is_mcp_tool_call` 与标题命中 Web 分支，移除权限选项按位置猜测的回退（无匹配选项时返回 `cancelled`），并对权限拒绝日志与提示做脱敏处理。
- **补充协议与架构文档**：新增 `docs/ACP_PROTOCOL_NOTES.md` 记录实测 AGY 协议行为，新增 `docs/ROADMAP.md` 规划自定义 Agent 替代失效 `disabledTools` 与双 Harness 双向能力协同方向，并同步更新 `_conf_schema.json` 与 `README.md` 配置说明。

## [0.2.1] - 2026-12-12

### 修复

- 修复 AstrBot 开启本地执行环境（`computer_use_runtime = local`）后，新建会话因 `<execution_environment>` 中 `astrbot_shell_session` 一句的 `poll` 一词被上游以 429 限流、群聊长时间无响应的问题。

### 变更

- **提示词改写规则化**：原先仅针对 Safe Mode 的单点替换，改为 `PROMPT_REWRITE_RULES` 规则列表，所有规则走同一流程，原文缺失时告警，生效后统一输出一条 debug 日志（`prompt_rewrite applied=[...]`）。当前规则：`safe_mode_role_play`、`shell_session_poll`。

## [0.2.0] - 2026-12-10

### 新增

- **会话持久化与跨重启恢复**：接入 AstrBot 标准插件 KV 存储持久化 `session_key -> acp_session_id` 映射；重启或热重载后通过 ACP `session/resume` 恢复既有会话，自动更新本地 HTTP MCP 端口并重新同步模型与思考深度。
- **历史失同步校验与超长历史保护**：通过会话 ID、历史长度及首尾哈希检测 `/clear`、删消息、回滚及 AstrBot 压缩；重建时超过阈值的历史自动经无工具临时会话摘要压缩，并统一按 UTF-8 字节预算截断，确保当前提问完整送达。
- **`agy` CLI 版本与协议能力检查**：握手阶段检测 CLI 版本与 `session/resume` / `session/close` 能力；不支持 ACP 或低于最低要求（`< 1.5.0`）时明确拦截并提示执行 `agy update`，低于推荐版本（`< 1.5.20`）或缺少恢复能力时自动降级并告警，状态同步展示于 `/agy status` 与 `/agy auth`。

### 变更

- **调整历史上下文注入位置**：不再将历史对话写入 `session/new` 的 `systemPrompt.append`（仅保留静态人设），改为经长度预检后随首轮用户消息注入，避免大历史触发上游限流。
- **按会话串行与旧轨迹清理**：同一会话的校验、重建与流式轮次统一串行执行，避免并发重叠打断正在生成的回复；失同步旧会话及无状态临时任务（`is_ephemeral`）用完后自动调用 `session/close` 并清理插件独立 profile 下的本地轨迹文件。

### 修复

- 修复长对话重建注入超长历史时触发服务端单条消息截断、导致用户当前提问丢失或答非所问的问题。
- 修复新建会话首轮执行失败时残留未初始化会话、导致后续轮次漏发历史上下文的问题。
- 修复无状态临时请求共享同一会话导致跨会话上下文串台的问题。

### 移除

- **移除预热空闲会话池（`warm_pool`）**：由按需创建与跨重启 `session/resume` 替代。
- **移除 `persona_and_session.max_session_turns_before_compact` 配置项**：不再按固定轮数强制重建会话，改由历史同步校验与 AGY 原生上下文管理自动处理。

## [0.1.2] - 2026-12-07

### 文档更新

- 更新插件简介与 README 说明。

## [0.1.1] - 2026-12-07

### 修复与规范适配

- **统一插件日志接口**：将 `provider.py`、`agy_acp/permission_guard.py` 及测试代码中的日志调用统一迁移至 `astrbot.api.logger`，符合 AstrBot 官方插件审核规范。
- **优先使用 AstrBot 公开 API**：`main.py` 与 `provider.py` 改由 `astrbot.api` / `astrbot.api.star` / `astrbot.api.provider` 导入 `FunctionTool`、`ToolSet`、`StarTools`、`Provider`、`LLMResponse`、`ProviderType`，并移除已废弃的 `@star.register` 装饰器。
- **移除硬编码路径与代理默认值残留**：改用 `StarTools.get_data_dir()` 动态解析插件数据目录；默认沙箱工作区自动落于插件数据目录下的 `workspace/`；`proxy_url` 默认留空并修复留空时被兜底覆盖导致无法禁用代理的问题。
- **管理指令权限收口**：为 `/agy status`、`/agy models`、`/agy auth`、`/agy login` 统一添加管理员权限校验（`@filter.permission_type(filter.PermissionType.ADMIN)`）。
- **安全模式提示词兼容性降级**：当 AstrBot 安全模式提示词文案发生变化、未匹配到目标替换句时，不再抛出 `ValueError` 中断对话，改为记录 `warning` 日志并原样透传。
- **元数据与版本声明修正**：将 `metadata.yaml` 中的 `astrbot_version` 修正为 `>=4.29.2,<5`（对齐 `current_message_event` 的实际引入版本），市场分类修正为 `provider_adapter`、省略 `support_platforms`（默认全平台支持），并同步清理 `README.md` 中的提供商名称、指令表与配置说明。

## [0.1.0] - 2026-12-06

### 初始发布

- 通过本机官方 `agy acp`（JSON-RPC 2.0 over stdio）协议注册自定义 AstrBot Chat Provider（`Antigravity ACP` / `Google Antigravity (ACP)`）。
- 实现进程内 `127.0.0.1` HTTP MCP 工具桥接，将 AstrBot `@llm_tool` 生态暴露给 Antigravity 内循环调用并过滤重复内置工具。
- 实现动静分离人设注入、ACP 会话池预热与复用、`PermissionGuard` 文件/终端沙箱策略。
- 提供 `/agy status`、`/agy models`、`/agy auth`、`/agy login [--abort]` 管理指令。
