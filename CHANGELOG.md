# Changelog

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/) 规范记录重要变更。

## [0.2.0] - 2026-12-10

### 架构升级与重大修复
- **标准 KV 持久化与 ACP `session/resume` 跨重启恢复**：接入 AstrBot `PluginKVStoreMixin`（`put_kv_data` / `get_kv_data` / `delete_kv_data`）持久化 `session_key -> acp_session_id` 及历史同步指纹；进程重启或插件重载后直接调用 `session/resume` 续接原会话、热更新本地 HTTP MCP 桥端口，并自动重新同步模型与思考深度；遇 `-32002` 等失效状态自动清理并回退新建。
- **彻底移除预热会话池，修复超长历史吞掉用户当前提问的致命 Bug**：移除 `warm_pool` 预热机制，消除预热命中时把超长历史（>192 KB）塞入 `blocks[0]` 导致 `agy` 服务端截断吞掉 `current_user`、引发答非所问的隐患；同时在 `build_prompt_blocks()` 中增加 **128 KB UTF-8 字节预算预检与安全截断**，优先保障最新提问与系统增量完整送达。
- **完善历史同步校验与双端压缩协同**：补齐 `last_history_head_hash`、`last_history_tail_hash` 与长度校验，精准识别 `/clear`、删消息、分叉回退与 AstrBot 上下文压缩，并为每个 `session_key` 增加并发互斥锁消除竞态；移除原有的固定 50 轮强制重建配置（`max_session_turns_before_compact`），正常对话直接交由 AGY 原生缓存与 `AutoCompact` 管理。
- **失同步清理与临时会话压缩**：失同步重建时先通过 `session/close` 与插件专属 profile 路径校验删除旧轨迹文件，避免残留与跨进程恢复冲突；待注入历史超过 **32 KB UTF-8** 时自动开启无工具临时 ACP 会话分块压缩历史，完成后立即关闭并清理磁盘文件（压缩异常时自动降级为字节截断）。
- **隔离临时任务（`is_ephemeral`）**：不再共享 `__ephemeral_test_session__`，改为每次独立创建、用完即关即删，彻底杜绝 AstrBot 内部压缩/探针请求与常规对话串台。
- **分级 `agy` CLI 版本与协议能力兼容检查**：`initialize` 时探测 `agentInfo.version` 与 `sessionCapabilities`（`resume` / `close`）。不支持 ACP 或版本 `< 1.5.0` 时严格拦截并提示 `agy update`；低于推荐版本（`< 1.5.20`）或缺失恢复/关闭能力时告警并自动优雅降级；状态信息已同步展示于 `/agy status` 与 `/agy auth`。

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
