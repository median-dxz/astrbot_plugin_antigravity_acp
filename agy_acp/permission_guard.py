"""Translate plugin permission settings into ACP disabledTools and runtime permission decisions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.api import logger

ASTRBOT_MCP_SERVER_NAME = "astrbot_tools"
_ASTRBOT_MCP_SERVER_RE = re.compile(rf"^{ASTRBOT_MCP_SERVER_NAME}(?:_[0-9a-fA-F]{{8}})?$")
SHELL_COMMAND_KEYS = ("command", "CommandLine", "command_line", "commandLine")

FILE_READ_TOOLS = (
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "grep_search",
    "find_by_name",
    "read_file",
)
FILE_WRITE_TOOLS = (
    "create_file",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "delete_file",
)
SHELL_TOOLS = (
    "run_command",
    "command_status",
    "send_command_input",
    "read_terminal",
)
WEB_TOOLS = (
    "search_web",
    "read_url_content",
)
SUBAGENT_TOOLS = (
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "send_message",
    "browser_subagent",
)


@dataclass(frozen=True)
class PermissionDenial:
    tool: str
    reason: str


class PermissionGuard:
    def __init__(
        self,
        cfg: dict[str, Any] | None = None,
        *,
        default_workspace_root: Path | None = None,
    ) -> None:
        cfg = cfg or {}
        self.enable_agy_web_search: bool = bool(cfg.get("enable_agy_web_search", True))
        self.enable_astrbot_mcp_bridge: bool = bool(cfg.get("enable_astrbot_mcp_bridge", True))
        raw_root = str(cfg.get("workspace_root") or "").strip()
        fallback_root = default_workspace_root or (Path.cwd() / "agy_workspace")
        self.workspace_root: Path = (
            Path(raw_root) if raw_root else fallback_root
        ).resolve(strict=False)
        self.file_access_policy: str = str(cfg.get("file_access_policy") or "readonly_workspace")
        self.shell_execution_policy: str = str(cfg.get("shell_execution_policy") or "disabled")
        self.shell_command_allowlist: list[str] = [
            str(item).strip()
            for item in (cfg.get("shell_command_allowlist") or [])
            if str(item).strip()
        ]
        self.enable_subagents: bool = bool(cfg.get("enable_subagents", False))

    def ensure_workspace(self) -> Path:
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        return self.workspace_root

    @staticmethod
    def all_disabled_tools() -> list[str]:
        """Return every known built-in tool for isolated utility sessions (e.g. compression)."""
        return list(
            dict.fromkeys(
                [
                    "run_workflow",
                    *WEB_TOOLS,
                    *FILE_READ_TOOLS,
                    *FILE_WRITE_TOOLS,
                    *SHELL_TOOLS,
                    *SUBAGENT_TOOLS,
                ]
            )
        )

    def disabled_tools(self) -> list[str]:
        """Build `_meta.antigravity.disabledTools` for `session/new`."""
        # Always disable run_workflow so 1.4.5 does not write skills/system/run-workflow/SKILL.md
        disabled: list[str] = ["run_workflow"]

        if not self.enable_agy_web_search:
            disabled.extend(WEB_TOOLS)

        if self.file_access_policy == "disabled":
            disabled.extend(FILE_READ_TOOLS)
            disabled.extend(FILE_WRITE_TOOLS)
        elif self.file_access_policy == "readonly_workspace":
            disabled.extend(FILE_WRITE_TOOLS)

        if self.shell_execution_policy == "disabled":
            disabled.extend(SHELL_TOOLS)

        if not self.enable_subagents:
            disabled.extend(SUBAGENT_TOOLS)

        # Deduplicate while preserving order
        return list(dict.fromkeys(disabled))

    def _is_within_workspace(self, candidate: str | Path) -> bool:
        try:
            resolved = Path(candidate).resolve(strict=False)
            return resolved == self.workspace_root or self.workspace_root in resolved.parents
        except Exception:
            return False

    @staticmethod
    def _select_option(options: list[dict[str, Any]], allow: bool) -> dict[str, Any]:
        target_kinds = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
        for kind in target_kinds:
            for opt in options:
                if opt.get("kind") == kind and opt.get("optionId"):
                    return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}
        return {"outcome": {"outcome": "cancelled"}}

    @staticmethod
    def _extract_astrbot_mcp_tool(kind: str, raw_input: dict[str, Any]) -> str | None:
        """Identify verified AGY 1.6.1 local AstrBot MCP tool calls (`ServerName`/`ToolName`/`Arguments`)."""
        if kind != "execute":
            return None
        server = raw_input.get("ServerName")
        tool = raw_input.get("ToolName")
        args = raw_input.get("Arguments")
        if (
            isinstance(server, str)
            and _ASTRBOT_MCP_SERVER_RE.fullmatch(server)
            and isinstance(tool, str)
            and tool.strip()
            and isinstance(args, dict)
        ):
            return tool.strip()
        return None

    def decide_permission(
        self, params: dict[str, Any]
    ) -> tuple[dict[str, Any], PermissionDenial | None]:
        """Handle `session/request_permission` and return `(acp_response, denial_or_none)`."""
        options: list[dict[str, Any]] = params.get("options") or []
        tool_call: dict[str, Any] = params.get("toolCall") or {}
        denial = self._check_permission(tool_call)
        return self._select_option(options, allow=denial is None), denial

    def _check_permission(self, tool_call: dict[str, Any]) -> PermissionDenial | None:
        tool_call_id = str(tool_call.get("toolCallId") or "")
        kind = str(tool_call.get("kind") or "")
        title = str(tool_call.get("title") or "")
        raw_input: dict[str, Any] = (
            tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
        )

        # 1. Interactive question prompt -> select first option so headless chat does not hang
        if tool_call_id.startswith("interaction_"):
            return None

        # 2. Explicit shell command fields always take precedence over MCP/title classification
        if any(key in raw_input for key in SHELL_COMMAND_KEYS):
            cmd = next((raw_input[k] for k in SHELL_COMMAND_KEYS if raw_input.get(k)), "")
            denial = self._evaluate_shell(str(cmd), raw_input)
            logger.info("Permission decision for shell: allow=%s", denial is None)
            return denial

        # 3. Local AstrBot MCP bridge tool call (verified AGY 1.6.1 execute/rawInput shape)
        mcp_tool = self._extract_astrbot_mcp_tool(kind, raw_input)
        if mcp_tool is not None:
            logger.info(
                "Permission decision for astrbot mcp [%s]: allow=%s",
                mcp_tool,
                self.enable_astrbot_mcp_bridge,
            )
            if self.enable_astrbot_mcp_bridge:
                return None
            return PermissionDenial(
                tool=mcp_tool,
                reason=f"AstrBot 工具 {mcp_tool} 的调用被拒绝",
            )

        # 4. Remaining execute requests (e.g. unknown MCP servers or shell calls without command key)
        if kind == "execute" or "run_command" in title:
            denial = self._evaluate_shell("", raw_input)
            logger.info("Permission decision for shell: allow=%s", denial is None)
            return denial

        # 5. Web search / URL fetch (structured kind only)
        if kind in ("search", "fetch"):
            logger.info("Permission decision for web: allow=%s", self.enable_agy_web_search)
            if self.enable_agy_web_search:
                return None
            return PermissionDenial(tool="web", reason="联网搜索与网页读取已被管理员禁用")

        # 6. File read / write / edit / delete
        locations = tool_call.get("locations") or []
        if kind in ("read", "edit", "delete") or locations:
            denial = self._evaluate_file(kind, locations, raw_input)
            logger.info(
                "Permission decision for file [%s]: allow=%s",
                kind or "unknown",
                denial is None,
            )
            return denial

        return None

    def _evaluate_shell(
        self, command: str, raw_input: dict[str, Any]
    ) -> PermissionDenial | None:
        if self.shell_execution_policy == "disabled":
            return PermissionDenial(tool="shell", reason="Shell 命令执行已被管理员禁用")
        cwd = (
            raw_input.get("cwd")
            or raw_input.get("Cwd")
            or raw_input.get("WorkingDirectory")
            or raw_input.get("working_dir")
            or raw_input.get("workingDir")
        )
        if cwd and not self._is_within_workspace(str(cwd)):
            return PermissionDenial(tool="shell", reason="Shell 命令工作目录超出允许的工作区范围")
        if self.shell_execution_policy == "workspace_unrestricted":
            return None
        if self.shell_execution_policy == "allowlist_only":
            stripped = command.strip()
            if stripped and any(stripped.startswith(p) for p in self.shell_command_allowlist):
                return None
            return PermissionDenial(tool="shell", reason="Shell 命令不在管理员允许的白名单内")
        return PermissionDenial(tool="shell", reason="Shell 命令执行被插件策略拒绝")

    def _evaluate_file(
        self,
        kind: str,
        locations: list[dict[str, Any]],
        raw_input: dict[str, Any],
    ) -> PermissionDenial | None:
        if self.file_access_policy == "disabled":
            return PermissionDenial(tool="file", reason="本地文件访问已被管理员禁用")
        if self.file_access_policy == "unrestricted":
            return None
        if kind in ("edit", "delete") and self.file_access_policy == "readonly_workspace":
            return PermissionDenial(
                tool="file",
                reason="当前仅允许只读访问工作区，禁止修改或删除文件",
            )

        paths: list[str] = [
            str(loc["path"]) for loc in locations if isinstance(loc, dict) and loc.get("path")
        ]
        for key in ("path", "Path", "TargetFile", "DirectoryPath", "SearchPath"):
            if val := raw_input.get(key):
                paths.append(str(val))
        if all(self._is_within_workspace(p) for p in paths):
            return None
        return PermissionDenial(tool="file", reason="文件访问路径超出允许的工作区范围")
