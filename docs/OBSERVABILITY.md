# 日志与可观测性说明

本文档说明 `astrbot_plugin_antigravity_acp` 的日志分级、关键阶段计时指标以及常见故障排查方式。

---

## 1. 日志分级与脱敏原则

为兼顾问题定位与隐私安全，插件日志遵循以下约定：

| 日志级别 | 记录内容 |
| :--- | :--- |
| **INFO** | ACP 子进程启动与退出、版本兼容性与协议能力摘要、ACP/MCP 就绪状态、服务端实际返回的模型与思考配置、失同步重建与临时会话压缩摘要统计、被调用的工具名称，以及每轮对话的首字耗时与总耗时摘要。 |
| **DEBUG** | 使用 `[ACP]` 前缀记录 RPC 起止、持久化恢复与临时会话关闭清理、本地 MCP 请求耗时、首个 chunk 到达时间、各阶段细分计时以及 Provider 聚合状态。 |
| **WARNING / ERROR** | CLI 版本过低或不兼容告警、降级模式警告、`session/resume` 回退重建原因、临时压缩失败降级原因、进程异常退出、RPC 超时或错误、认证失效、执行中止错误（`AcpExecutionError`），以及经过脱敏的服务端异常栈位置。 |

**脱敏边界**：
- 不在协议或诊断日志中输出用户消息正文、模型回复正文、思考正文。
- 不记录工具调用参数（`arguments`）和返回值载荷。
- 不记录认证 token、Authorization 头或源码上下文行。

---

## 2. 关键阶段与耗时拆解

开启 `DEBUG` 日志后，单轮对话会携带统一的 `trace` 标识，便于串联整个链路：

| 事件 / 指标 | 说明 |
| :--- | :--- |
| `provider_start` | Provider 开始处理本轮请求，生成或继承本次 `trace`。 |
| `turn_start` / `acquired` | 会话管理层开始执行；`source` 标明会话来源（`reused` / `resumed` / `created` / `rebuilt` / `ephemeral`），`acquire_ms` 为获取、恢复或重建会话耗时。 |
| `prepared` | 细分 `runtime_ms`（等待子进程就绪与兼容探测）、`acquire_ms`（获取会话）、`lock_ms`（等待会话锁）、`config_ms`（切换模型或思考档位）。 |
| `rpc_start` / `rpc_end` | JSON-RPC 请求发送与完成时机（含 `new:chat`、`resume:chat`、`new:compress`、`close:cleanup` 等 `purpose`）；`wait_ms` 为等待服务端响应耗时，`outcome` 标识成功或 `error_or_cancelled`。 |
| `rpc_config` | `session/new`、`session/resume` 或 `session/set_config_option` 返回的权威 `configOptions` 结果。 |
| `raw_first_update` / `raw_first_thought` / `raw_first_message` | 收到首个协议通知、首个非空思考块、首个非空正文块的时刻。 |
| `manager_first_message` / `provider_first_message` | 管理层与 Provider 首次产出正文的时刻，`receive_to_yield_ms` 反映本地队列与转发开销。 |
| `mcp_start` / `mcp_end` | 本地 HTTP MCP 回调的方法名、状态码与处理耗时。 |
| `turn_end` / `provider_final` | 本轮总耗时（`first_text_ms`、`prompt_to_first_text_ms`）与聚合字符数统计。 |

### 延迟定位思路

1. **`runtime_ms` 偏高**：通常出现在首次启动或重载后等待 `agy acp` 完成初始化握手期间。
2. **`acquire_ms` 偏高**：触发了跨重启 `session/resume`，或因历史失同步超过 32 KB 触发了临时会话压缩后再重建。
3. **`config_ms` 偏高**：本轮切换了模型/思考档位，或跨进程 `session/resume` 后服务端重置为默认模型触发配置重同步。
4. **`rpc_sent` 很早但 `raw_first_message` 很晚**：延迟位于 ACP 后端、代理网络或上游模型推理侧。

---

## 3. 常见异常与排查

### `agy` CLI 版本不兼容或降级（`AcpIncompatibleVersionError`）

- **严格拦截**：当 `agy` 不支持 `acp` 子命令、`initialize` 握手失败或版本低于最低要求（`< 1.5.0`）时，聊天请求会直接返回 `【Google Antigravity 兼容性提示】`，`/agy status` 与 `/agy auth` 也会标注不兼容原因。请在本机执行 `agy update` 升级官方 CLI 后重试。
- **降级兼容**：当 `agy` 版本满足最低要求但低于推荐版本（`< 1.5.20`）或缺少 `session/resume` / `session/close` 能力声明时，插件会输出 `WARNING` 日志并在运行期自动降级为内存复用模式（重启后不续接旧会话），不影响正常对话。

### 未认证或认证失效（错误码 `-32000`）

- 当 ACP 在 `session/new` 或 `session/resume` 返回 `-32000` 时，插件会快速失败并抛出 `AcpAuthenticationRequiredError`，不会在聊天链路中静默阻塞重试。
- 使用 `/agy auth` 查看认证状态。发送 `/agy login` 在本机浏览器授权，或私聊发送 `/agy login --no-browser` 后用 `/agy login --code <授权码>` 提交授权码。可用 `/agy login --abort` 中止等待。

### 服务端执行中止（`AcpExecutionError`）

- 当 CLI 将错误提示（如 `⚠ Agent execution terminated due to error.`）或错误状态作为通知返回时，管理层会拦截该错误，不将其视为正常回复，也不递增有效会话轮数。
- 插件会自动检查本次进程对应的独立 profile 诊断日志，提取 `agent executor error` 详情（例如地区限制或接口错误）并反馈给调用方。

### 思考摘要未显示

- 配置项 `stream_thoughts` 仅控制插件是否将 ACP 返回的 `agent_thought_chunk` 转发到流式输出中。
- 若上游模型或当前 CLI 版本未返回思考摘要块，开启该开关不会凭空生成思考内容。
