# Changelog

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/) 规范记录重要变更。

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
