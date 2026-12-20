# AGY ACP 实测协议行为记录

本文档仅记录经真实 `agy acp` 抓包、本地复现或会话记录验证的协议细节，作为权限与兼容性实现的依据。

> **维护约束**：严禁根据猜测在代码中添加“以防万一”的协议字段兼容分支。新增兼容逻辑前应先在此登记验证版本、实际观测样本与边界说明。

---

## 1. `session/request_permission`：MCP 工具调用结构

- **验证版本**：`agy` 1.6.1
- **验证方式**：真实 `agy acp` 复现实验与本机 AGY 会话记录核验
- **关联代码**：`agy_acp/permission_guard.py`、`agy_acp/session_manager.py`

### 实际观测

1. 捕获到的权限请求**不包含 `_meta` 字段**，且 `toolCall.kind` 为 `"execute"`（与 Shell 命令相同）：

   ```json
   {
     "kind": "execute",
     "title": "MCP Tool tavily_extract_web_page",
     "rawInput": {
       "Arguments": {
         "extract_depth": "basic",
         "url": "https://example.com/"
       },
       "ServerName": "astrbot_tools",
       "ToolName": "tavily_extract_web_page"
     }
   }
   ```

2. 插件在 `session/new` / `session/resume` 中注册的 `mcpServers` 名称为 `astrbot_tools`，但在本机实际会话记录中观测到了 8 位十六进制后缀形态：

   ```text
   astrbot_tools_efbc66ac/tavily_extract_web_page
   ```

### 当前实现策略

- 仅当 `kind == "execute"`、`rawInput` 不包含任何 Shell 命令键、`ServerName` / `ToolName` 为非空字符串、`Arguments` 为 `dict`，且 `ServerName` 匹配 `astrbot_tools` 或 `astrbot_tools_<8位十六进制>` 时，才进入本地 AstrBot MCP 桥接策略。
- 其他 MCP 服务器名、非 `execute`（如 `edit`）请求，以及携带空 Shell 命令键的请求均不享受该规则。
- 权限选项选择仅按 ACP `kind` 匹配，找不到匹配选项时返回 `cancelled`，不按数组位置猜测语义。
- **已移除的历史推测字段**：初始版本曾检查 `_meta.is_mcp_tool_call`，经追溯无 AGY 协议证据支持，已移除。

### 尚未证实的边界

- 尚未证实 AGY 后续版本是否始终使用 8 位十六进制后缀格式；如后续版本改变后缀规则，需在实测后再更新匹配策略。
- `ServerName` 匹配仅属于名称识别，本身无法单独从密码学或网络层面证明目标服务身份（安全隔离仍依赖插件独立 profile 目录与本地 `127.0.0.1` MCP 桥接）。

---

## 2. `session/request_permission` 拒绝后的 `session/prompt` 行为

- **验证版本**：`agy` 1.6.1
- **验证方式**：真实 `agy acp` 权限拒绝复现实验与插件运行日志核验
- **关联代码**：`agy_acp/session_manager.py`、`provider.py`

### 实际观测

当插件对 `session/request_permission` 返回拒绝后：

1. AGY 取消工具执行并终止本轮推理，不再推送任何 `agent_message_chunk`。
2. `session/prompt` 仍返回 `{"stopReason": "end_turn"}`（而非错误状态）。

### 当前实现策略

- 单轮对话独立记录权限拒绝列表；若未触发主动取消（`abort_signal` 未置位且 `stopReason != "cancelled"`）、未产出任何有效正文且存在权限拒绝，则抛出 `AcpPermissionDeniedError`，由 Provider 以 `LLMResponse(role="err")` 返回脱敏后的失败原因。
- 该失败轮次会使当前 ACP 会话（含已复用会话）失效并清理，避免 AGY 侧残留中断轮次导致下一轮与 AstrBot 历史失同步。

---

其他通用架构与异常行为说明（如 `session/resume` 重同步、`-32000` / `-32002`、日志脱敏规范）见 [ARCHITECTURE.md](ARCHITECTURE.md) 与 [OBSERVABILITY.md](OBSERVABILITY.md)。
