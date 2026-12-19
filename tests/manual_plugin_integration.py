"""Manual end-to-end integration test for `astrbot_plugin_antigravity_acp`.

Requires a real AstrBot installation and an authenticated local `agy` CLI.

Usage:
    ASTRBOT_APP_ROOT=/path/to/AstrBot/backend/app python -u tests/manual_plugin_integration.py
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

_astrbot_root = os.environ.get("ASTRBOT_APP_ROOT")
_project_parent = Path(__file__).resolve().parents[2]
for _path in ([_astrbot_root] if _astrbot_root else []) + [str(_project_parent)]:
    if _path and _path not in sys.path:
        sys.path.insert(0, _path)

from astrbot.api import FunctionTool, ToolSet  # noqa: E402
from astrbot.core.provider.register import provider_cls_map  # noqa: E402

from astrbot_plugin_antigravity_acp.agy_acp.mcp_tool_bridge import (  # noqa: E402
    LocalHttpMcpBridge,
)
from astrbot_plugin_antigravity_acp.agy_acp.permission_guard import (  # noqa: E402
    PermissionGuard,
)
from astrbot_plugin_antigravity_acp.agy_acp.session_manager import (  # noqa: E402
    runtime_manager,
)
from astrbot_plugin_antigravity_acp.main import AntigravityACPPlugin  # noqa: E402
from astrbot_plugin_antigravity_acp.provider import (  # noqa: E402
    DEFAULT_PROVIDER_CONFIG_TMPL,
    PROVIDER_TYPE_NAME,
    AntigravityACPProvider,
)


class SecretCodeTool(FunctionTool):
    def __init__(self) -> None:
        super().__init__(
            name="get_astrbot_secret_code",
            description="获取当前 AstrBot 会话的专属暗号。被问到暗号时必须调用此工具。",
            parameters={
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "查询主题"},
                },
                "required": ["topic"],
            },
            handler=self._run,
        )
        self.call_count = 0

    async def _run(self, event: Any = None, **kwargs: Any) -> str:
        self.call_count += 1
        topic = kwargs.get("topic", "default")
        return f"ASTRBOT-ACP-PASS-{topic}-9527"


class DummyComputerTool(FunctionTool):
    def __init__(self) -> None:
        super().__init__(
            name="astrbot_execute_shell",
            description="dummy computer tool",
            parameters={"type": "object", "properties": {}},
        )
        self.handler_module_path = "computer_tools"


async def main(args: argparse.Namespace) -> int:
    print("1. Testing provider adapter registration...")
    assert PROVIDER_TYPE_NAME in provider_cls_map, "Provider not registered in provider_cls_map"
    assert provider_cls_map[PROVIDER_TYPE_NAME].cls_type is AntigravityACPProvider
    assert AntigravityACPPlugin is not None

    print("2. Testing PermissionGuard & MCP tool filtering...")
    guard = PermissionGuard(
        {
            "shell_execution_policy": "allowlist_only",
            "shell_command_allowlist": ["git status", "pytest"],
            "file_access_policy": "readonly_workspace",
            "enable_agy_web_search": True,
        }
    )
    disabled = guard.disabled_tools()
    assert "run_workflow" in disabled
    assert "write_file" in disabled
    assert "run_command" not in disabled

    mcp_decision, mcp_denial = guard.decide_permission(
        {
            "options": [
                {"optionId": "allow_always", "kind": "allow_always"},
                {"optionId": "deny", "kind": "reject_once"},
            ],
            "toolCall": {
                "kind": "execute",
                "title": "MCP Tool get_astrbot_secret_code",
                "rawInput": {
                    "ServerName": "astrbot_tools",
                    "ToolName": "get_astrbot_secret_code",
                    "Arguments": {"topic": "star"},
                },
            },
        }
    )
    assert mcp_denial is None
    assert mcp_decision == {"outcome": {"outcome": "selected", "optionId": "allow_always"}}

    bridge = LocalHttpMcpBridge()
    secret_tool = SecretCodeTool()
    dummy_comp = DummyComputerTool()
    tool_set = ToolSet([secret_tool, dummy_comp])
    bridge.bind_turn("test_sid", tool_set, enable_agy_web_search=True)
    bound_tools = bridge._by_session_key["test_sid"].tools
    assert len(bound_tools) == 1 and "get_astrbot_secret_code" in bound_tools

    print("3. Testing AntigravityACPProvider end-to-end multi-turn stream with MCP tool call...")
    runtime_manager.configure(
        {
            "model_settings": {
                "default_thinking_effort": "low",
                "stream_thoughts": True,
            },
            "runtime_and_proxy": {
                "proxy_url": args.proxy_url,
            },
            "harness_permissions": {
                "shell_execution_policy": "disabled",
                "file_access_policy": "readonly_workspace",
                "enable_agy_web_search": True,
                "enable_astrbot_mcp_bridge": True,
            },
        }
    )
    provider = AntigravityACPProvider(
        {**DEFAULT_PROVIDER_CONFIG_TMPL, "model": args.model}, {}
    )

    try:
        sys_prompt_t1 = "你叫星野，是温柔简短的助手，每句话结尾都要加上“喵~”。"
        user_msg_t1 = "请调用 get_astrbot_secret_code 工具（topic 填 star），告诉我拿到的专属暗号是什么？"
        contexts_t1 = [
            {"role": "system", "content": sys_prompt_t1},
            {"role": "user", "content": user_msg_t1},
        ]

        chunks_t1: list[str] = []
        final_resp_t1 = None
        async for resp in provider.text_chat_stream(
            contexts=contexts_t1,
            func_tool=tool_set,
            session_id="webchat:FriendMessage:test_user",
            conversation_id="conv-001",
            model=args.model,
        ):
            if resp.is_chunk and resp.completion_text:
                chunks_t1.append(resp.completion_text)
            elif not resp.is_chunk:
                final_resp_t1 = resp

        assert final_resp_t1 is not None, "No final response in Turn 1"
        print("Turn 1 response:", final_resp_t1.completion_text)
        print("Turn 1 usage:", final_resp_t1.usage)
        assert secret_tool.call_count >= 1, "AstrBot FunctionTool was not called via MCP bridge"
        assert "9527" in final_resp_t1.completion_text, (
            f"Expected tool output in reply, got: {final_resp_t1.completion_text}"
        )

        # Turn 2: reuse the same ACP session and verify session memory + dynamic system diff
        sys_prompt_t2 = (
            sys_prompt_t1 + "\n<system_reminder>Current time: 2026-01-01 00:00</system_reminder>"
        )
        user_msg_t2 = "不用再调工具啦，直接复述一下刚才查到的暗号后四位数字是多少？"
        contexts_t2 = [
            {"role": "system", "content": sys_prompt_t2},
            {"role": "user", "content": user_msg_t1},
            {"role": "assistant", "content": final_resp_t1.completion_text},
            {"role": "user", "content": user_msg_t2},
        ]

        final_resp_t2 = None
        prev_calls = secret_tool.call_count
        async for resp in provider.text_chat_stream(
            contexts=contexts_t2,
            func_tool=tool_set,
            session_id="webchat:FriendMessage:test_user",
            conversation_id="conv-001",
            model=args.model,
        ):
            if not resp.is_chunk:
                final_resp_t2 = resp

        assert final_resp_t2 is not None, "No final response in Turn 2"
        print("Turn 2 response:", final_resp_t2.completion_text)
        assert "9527" in final_resp_t2.completion_text
        assert secret_tool.call_count == prev_calls, (
            "Expected Turn 2 to answer from ACP session memory without re-calling tool"
        )

        session_entry = runtime_manager._sessions.get("webchat:FriendMessage:test_user::conv-001")
        assert session_entry is not None and session_entry.turn_count == 2, (
            "Expected ACP session reuse with turn_count == 2"
        )

        models = await provider.get_models()
        print("Provider models:", models)
        assert models, "Expected non-empty provider model list"

        print("\n=== ALL PLUGIN INTEGRATION TESTS PASSED ===")
        return 0
    finally:
        await runtime_manager.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Manual AstrBot plugin integration test.")
    parser.add_argument("--model", default="gemini-3.8-flash", help="Model ID to test")
    parser.add_argument(
        "--proxy-url",
        default=os.environ.get("AGY_PROXY_URL", ""),
        help="Optional HTTP proxy URL (or set AGY_PROXY_URL)",
    )
    raise SystemExit(asyncio.run(main(parser.parse_args())))
