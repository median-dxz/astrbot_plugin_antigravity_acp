# 路线图 (Roadmap)

本文档记录 `astrbot_plugin_antigravity_acp` 计划中的架构演进方向，保持清晰、按需推进。

---

## 1. 以自定义 Agent 替代失效的 `disabledTools`

- **实测现状（`agy` 1.6.1）**：
  - `agy acp` 不会解析 `session/new` / `session/resume` 中的 `_meta.antigravity.disabledTools`（`initialize` 亦未声明该能力），且原有列表中包含旧版 IDE 工具名，当前仅靠运行期 `PermissionGuard` 拦截。
  - `agy acp` 真正支持从模型视野隐藏内置工具的机制是 **Custom Agent（`.md` YAML frontmatter：`excludeDefaultComponents` + 精确 `tools` 白名单）配合 `--agent <name>` 启动**。
  - 需要注意：`agy acp` 在 `session/resume` 恢复既有轨迹时会忽略新的 `--agent` 覆盖，沿用旧会话创建时绑定的 Agent。
- **规划改动**：
  - 根据插件配置在独立 profile 下自动生成并维护 Custom Agent 定义，启动 `agy acp --agent <name>`，同时移除无效的 `_meta.antigravity.disabledTools`。
  - 在会话持久化记录中保存能力/Agent 配置指纹：配置未变时正常 `session/resume` 复用；用户切换能力配置后自动触发会话重建，避免旧对话沿用旧工具集。

---

## 2. 双 Harness 能力归属与权限解耦

当前插件在 MCP 桥接层默认屏蔽了 AstrBot 侧的 `computer_tools`、4.30+ 原生 `subagent` 以及重复搜索工具，本质上仍是以 AGY 侧能力为默认中心。

在完成上述自定义 Agent 机制后，计划演进为**由用户配置明确决定能力归属的双向取舍模型**：

1. **选择由 AstrBot 侧承载对应能力**
   - 放行 AstrBot 侧工具经 MCP 桥接透传，遵循 AstrBot 自身的权限与沙箱体系；
   - 通过自定义 Agent 真正禁用对应的 AGY 原生能力，并忽略本插件侧针对 AGY 的对应权限配置（本插件权限配置仅针对 AGY 原生工具，不越权接管 AstrBot 侧权限）。
   - *已知边界*：AstrBot 4.30+ 原生 `subagent` 工具依赖宿主私有 `_runtime`，在宿主提供公开透传方式前暂仅支持 AGY 侧或关闭。

2. **选择由 AGY 侧承载对应能力**
   - 在架构上抽离一个**专门负责屏蔽 AstrBot 侧能力的模块**（与 `LocalHttpMcpBridge` 协议传输解耦）；
   - 由该模块同步负责提示词维护：明确告知模型上游系统提示词中提及的对应 AstrBot 工具已移除/不可用，消除工具被过滤但上游指令仍残留导致的上下文不一致。
