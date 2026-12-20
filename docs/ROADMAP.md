# 路线图 (Roadmap)

本文档记录 `astrbot_plugin_antigravity_acp` 计划中的架构演进方向，保持清晰、按需推进。

---

## 双 Harness 能力归属与权限解耦

当前插件在 MCP 桥接层默认屏蔽了 AstrBot 侧的 `computer_tools`、4.30+ 原生 `subagent` 以及重复搜索工具，本质上仍是以 AGY 侧能力为默认中心。

后续计划将其演进为**由用户配置明确决定能力归属的双向取舍模型**：

1. **选择由 AstrBot 侧承载对应能力**
   - 放行 AstrBot 侧工具经 MCP 桥接透传，遵循 AstrBot 自身的权限与沙箱体系；
   - 自动禁用对应的 AGY 原生能力（经 `disabledTools`），并忽略本插件侧针对 AGY 的对应权限配置（本插件权限配置仅针对 AGY 原生工具，不越权接管 AstrBot 侧权限）。

2. **选择由 AGY 侧承载对应能力**
   - 在架构上抽离一个**专门负责屏蔽 AstrBot 侧能力的模块**（与 `LocalHttpMcpBridge` 协议传输解耦）；
   - 由该模块同步负责提示词维护：明确告知模型上游系统提示词中提及的对应 AstrBot 工具已移除/不可用，消除工具被过滤但上游指令仍残留导致的上下文不一致。
