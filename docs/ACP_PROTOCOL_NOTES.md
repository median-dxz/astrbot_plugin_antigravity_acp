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

## 3. `usage_update` 与 `session/prompt` Token 统计语义

- **验证版本**：`agy` 1.6.4
- **验证方式**：真实 `agy acp` 多步 MCP 工具调用回合（2 次串行工具调用、4 步内部 `PLANNER_RESPONSE`）与纯对话单步回合，并与对应会话的 `transcript.jsonl` 逐步交叉核对。
- **关联代码**：`agy_acp/session_manager.py`、`provider.py`

### 实际观测

1. **`session/update` 推送 `sessionUpdate: "usage_update"`**：
   - 建会初始先发送复位通知：`{"sessionUpdate": "usage_update", "used": 0, "size": 1048576}`。
   - 每步内部 LLM 调用结束后推送最新上下文占用，`used` 与 `transcript.jsonl` 中该步的 `input_tokens + cache_read_tokens + output_tokens` 完全一致：
     - Turn 1（4 步）：`used` 依次为 `12461 -> 12697 -> 12812 -> 12958`；其中最后一步 `step_index: 8` 为 `2174 + 10679 + 105 = 12958`。
     - Turn 2（1 步）：`used` 为 `13063`，对应 `2238 + 10804 + 21 = 13063`。

2. **`session/prompt` 返回的 `usage`（及 `_meta.antigravity.turnUsage`）是整轮累计值，且满足 `totalTokens == inputTokens + cachedReadTokens + outputTokens`**：
   - Turn 1：

     ```json
     {
       "inputTokens": 19173,
       "outputTokens": 603,
       "cachedReadTokens": 31152,
       "cachedWriteTokens": 0,
       "thoughtTokens": 312,
       "totalTokens": 50928
     }
     ```

     其中 `19173 + 31152 + 603 = 50928`（`inputTokens` 已经是非缓存输入 `input_other`，`outputTokens` 已经包含 `thoughtTokens`）。
   - Turn 2：`2238 + 10804 + 21 = 13063`（`thoughtTokens: 19` 已包含在 `outputTokens: 21` 内）。

### 当前实现策略

- 在 `session_manager.py` 单轮循环中捕获 `usage_update`，仅记录最后一个 `used > 0` 的整型值（排除 `bool` 与初始 `used: 0` 复位通知），通过 `"final"` dict 的 `context_token_usage` 字段传给 Provider。
- 在 `provider.py` 中：
  - 构造最终 `LLMResponse` 后通过属性赋值 `final_resp.context_token_usage = final_context_token_usage`（因 AstrBot `LLMResponse.__init__` 未声明该参数，不能作为构造参数传入）。
  - 修正 `_build_token_usage()` 映射为 `input_other = inputTokens`、`input_cached = cachedReadTokens`、`output = outputTokens`，不再重复扣减 `cachedReadTokens` 或重复累加 `thoughtTokens`。

### 尚未证实的边界

- 所有实测样本中 `cachedWriteTokens` 均为 `0`，当前未将其推测性计入 `input_other` 或 `input_cached`。
- 若较旧版本 `agy` 不发送 `usage_update`，`context_token_usage` 保持 `None`，回退至 AstrBot 默认行为。

---

## 4. 同会话多块静默喂入历史行为

- **验证版本**：`agy` 1.6.4
- **验证方式**：真实 `agy acp` 单会话连续 2 轮 `session/prompt` 实测（第 1 块 ~33.6 KB 并埋入“立刻查今天天气”诱饵指令，第 2 块附带跨块摘要请求）。
- **关联代码**：`agy_acp/prompt_builder.py`、`agy_acp/session_manager.py`

### 实际观测

- 前置块附加 `[SYSTEM NOTICE]` 要求仅回复 `OK`、不回答历史问题且不调用工具后：
  - CHUNK 1：`elapsed_ms=3373`、`tool_calls=[]`、`REPLY: 'OK'`。
  - CHUNK 2：命中 `cachedReadTokens=18140`，`tool_calls=[]`，完整无损提取出第 1 块与第 2 块中的全部关键事实。

### 当前实现策略

- 彻底移除插件内置临时会话预压缩，所有新建/重建及 `is_ephemeral` 会话超出单消息预算的历史统一按 `100 KB` 在同一会话内静默分块喂入，内部消费前置块响应且不向 AstrBot `yield` 任何内容。

---

其他通用架构与异常行为说明（如 `session/resume` 重同步、`-32000` / `-32002`、日志脱敏规范）见 [ARCHITECTURE.md](ARCHITECTURE.md) 与 [OBSERVABILITY.md](OBSERVABILITY.md)。
