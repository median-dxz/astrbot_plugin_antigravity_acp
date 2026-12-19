"""Unit tests for PermissionGuard MCP compatibility and option selection safety."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _stubs import CaptureLogger, ensure_astrbot_api  # noqa: E402

ensure_astrbot_api()

from agy_acp import permission_guard as permission_guard_mod  # noqa: E402
from agy_acp.permission_guard import PermissionGuard  # noqa: E402

# Reject appears before allow with opaque IDs so positional option selection fails immediately.
STD_OPTIONS = [
    {"optionId": "opt_r", "kind": "reject_once"},
    {"optionId": "opt_a", "kind": "allow_once"},
]


def _mcp_req(
    server: str,
    tool: str = "tavily_extract_web_page",
    *,
    kind: str = "execute",
    args: dict | None = None,
    extra_input: dict | None = None,
    session_id: str = "sid-1",
) -> dict:
    raw_input = {
        "ServerName": server,
        "ToolName": tool,
        "Arguments": {} if args is None else args,
        **(extra_input or {}),
    }
    return {
        "sessionId": session_id,
        "options": STD_OPTIONS,
        "toolCall": {"kind": kind, "title": f"MCP Tool {tool}", "rawInput": raw_input},
    }


def _shell_req(cmd: str, *, title: str = "run_command", session_id: str = "sid-1") -> dict:
    return {
        "sessionId": session_id,
        "options": STD_OPTIONS,
        "toolCall": {"kind": "execute", "title": title, "rawInput": {"CommandLine": cmd}},
    }


class PermissionGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.capture = CaptureLogger()
        patcher = patch.object(permission_guard_mod, "logger", self.capture)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_local_astrbot_mcp_and_hex_suffix_follow_bridge_toggle(self) -> None:
        enabled = PermissionGuard(
            {"enable_astrbot_mcp_bridge": True, "shell_execution_policy": "disabled"}
        )
        for server in ("astrbot_tools", "astrbot_tools_efbc66ac"):
            with self.subTest(server=server):
                resp = enabled.decide_permission(
                    _mcp_req(server, args={"url": "https://example.com/?token=SECRET_ARG"})
                )
                self.assertEqual(resp, {"outcome": {"outcome": "selected", "optionId": "opt_a"}})
        self.assertNotIn("SECRET_ARG", self.capture.buffer.getvalue())

        disabled = PermissionGuard(
            {"enable_astrbot_mcp_bridge": False, "shell_execution_policy": "workspace_unrestricted"}
        )
        resp = disabled.decide_permission(_mcp_req("astrbot_tools_efbc66ac"))
        self.assertEqual(resp, {"outcome": {"outcome": "selected", "optionId": "opt_r"}})

    def test_non_local_mcp_shell_key_and_edit_bypass_attempts_stay_denied(self) -> None:
        guard = PermissionGuard(
            {
                "enable_astrbot_mcp_bridge": True,
                "shell_execution_policy": "disabled",
                "file_access_policy": "readonly_workspace",
            }
        )
        cases = [
            ("unknown_server", _mcp_req("other_mcp_server", "run_anything")),
            ("non_hex_suffix", _mcp_req("astrbot_tools_other", "tavily_extract_web_page")),
            ("edit_kind", _mcp_req("astrbot_tools", "tavily_extract_web_page", kind="edit")),
            ("empty_shell_key", _mcp_req("astrbot_tools", extra_input={"CommandLine": ""})),
            ("shell_with_mcp_fields", _mcp_req("astrbot_tools", extra_input={"CommandLine": "rm"})),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                resp = guard.decide_permission(payload)
                self.assertEqual(resp, {"outcome": {"outcome": "selected", "optionId": "opt_r"}})

    def test_denial_logs_redact_command_args_and_cancel_when_no_reject_option(self) -> None:
        guard = PermissionGuard({"shell_execution_policy": "disabled"})
        req = _shell_req("demo --token SECRET_TOKEN", title="Run demo --token SECRET_TOKEN")
        resp = guard.decide_permission(req)
        self.assertEqual(resp, {"outcome": {"outcome": "selected", "optionId": "opt_r"}})
        self.assertNotIn("SECRET_TOKEN", self.capture.buffer.getvalue())

        allow_only = {**req, "options": [{"optionId": "only_allow", "kind": "allow_once"}]}
        self.assertEqual(guard.decide_permission(allow_only), {"outcome": {"outcome": "cancelled"}})


if __name__ == "__main__":
    unittest.main()
