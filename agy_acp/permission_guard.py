"""Translate plugin permission settings into ACP disabledTools and runtime permission decisions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from astrbot.api import logger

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
        if options:
            fallback = options[0] if allow else options[-1]
            return {"outcome": {"outcome": "selected", "optionId": fallback["optionId"]}}
        return {"outcome": {"outcome": "cancelled"}}

    def decide_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """Handle `session/request_permission` from `agy_acp_server`."""
        options: list[dict[str, Any]] = params.get("options") or []
        tool_call: dict[str, Any] = params.get("toolCall") or {}
        tool_call_id = str(tool_call.get("toolCallId") or "")
        kind = str(tool_call.get("kind") or "")
        title = str(tool_call.get("title") or "")
        raw_input: dict[str, Any] = (
            tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
        )
        meta: dict[str, Any] = (
            tool_call.get("_meta") if isinstance(tool_call.get("_meta"), dict) else {}
        )

        # 1. Interactive question prompt -> select first option so headless chat does not hang
        if tool_call_id.startswith("interaction_"):
            return self._select_option(options, allow=True)

        # 2. MCP tool call -> allow our local AstrBot MCP bridge automatically
        if meta.get("is_mcp_tool_call"):
            mcp_info = meta.get("mcp") if isinstance(meta.get("mcp"), dict) else {}
            server_name = mcp_info.get("server", "")
            if server_name == "astrbot_tools":
                return self._select_option(options, allow=self.enable_astrbot_mcp_bridge)
            return self._select_option(options, allow=True)

        # 3. Web search / URL fetch
        if kind in ("search", "fetch") or any(t in title for t in WEB_TOOLS):
            return self._select_option(options, allow=self.enable_agy_web_search)

        # 4. Shell command execution
        cmd = (
            raw_input.get("command")
            or raw_input.get("CommandLine")
            or raw_input.get("command_line")
            or raw_input.get("commandLine")
        )
        if kind == "execute" or cmd is not None or "run_command" in title:
            allow = self._check_shell(str(cmd or ""), raw_input)
            logger.info("Permission decision for shell [%s]: allow=%s", cmd, allow)
            return self._select_option(options, allow=allow)

        # 5. File read / write / edit / delete
        locations = tool_call.get("locations") or []
        if kind in ("read", "edit", "delete") or locations:
            allow = self._check_file(kind, locations, raw_input)
            logger.info("Permission decision for file [%s %s]: allow=%s", kind, locations, allow)
            return self._select_option(options, allow=allow)

        return self._select_option(options, allow=True)

    def _check_shell(self, command: str, raw_input: dict[str, Any]) -> bool:
        if self.shell_execution_policy == "disabled":
            return False
        cwd = (
            raw_input.get("cwd")
            or raw_input.get("Cwd")
            or raw_input.get("WorkingDirectory")
            or raw_input.get("working_dir")
            or raw_input.get("workingDir")
        )
        if cwd and not self._is_within_workspace(str(cwd)):
            return False
        if self.shell_execution_policy == "workspace_unrestricted":
            return True
        if self.shell_execution_policy == "allowlist_only":
            stripped = command.strip()
            if not stripped:
                return False
            return any(stripped.startswith(prefix) for prefix in self.shell_command_allowlist)
        return False

    def _check_file(
        self,
        kind: str,
        locations: list[dict[str, Any]],
        raw_input: dict[str, Any],
    ) -> bool:
        if self.file_access_policy == "disabled":
            return False
        if self.file_access_policy == "unrestricted":
            return True
        is_write = kind in ("edit", "delete")
        if is_write and self.file_access_policy == "readonly_workspace":
            return False

        paths: list[str] = [
            str(loc["path"]) for loc in locations if isinstance(loc, dict) and loc.get("path")
        ]
        for key in ("path", "Path", "TargetFile", "DirectoryPath", "SearchPath"):
            if val := raw_input.get(key):
                paths.append(str(val))
        return all(self._is_within_workspace(p) for p in paths)
