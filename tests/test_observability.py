"""Unit tests for diagnostic logging, error handling, and sensitive data redaction."""

from __future__ import annotations

import asyncio
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path

from unittest.mock import patch

from aiohttp import ClientSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _stubs import CaptureLogger, ensure_astrbot_api  # noqa: E402

ensure_astrbot_api()

from agy_acp import acp_client as acp_client_mod  # noqa: E402
from agy_acp import mcp_tool_bridge as mcp_tool_bridge_mod  # noqa: E402
from agy_acp import prompt_builder as prompt_builder_mod  # noqa: E402
from agy_acp import session_manager as session_manager_mod  # noqa: E402
from agy_acp.acp_client import AcpClient, AcpError  # noqa: E402
from agy_acp.mcp_tool_bridge import LocalHttpMcpBridge  # noqa: E402
from agy_acp.prompt_builder import _adapt_astrbot_safety_prompt  # noqa: E402
from agy_acp.session_manager import AcpExecutionError, AntigravitySessionManager  # noqa: E402


class ObservabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        capture = CaptureLogger()
        self.output = capture.buffer
        for mod in (acp_client_mod, mcp_tool_bridge_mod, prompt_builder_mod, session_manager_mod):
            patcher = patch.object(mod, "logger", capture)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_rpc_errors_propagate_and_clear_pending_state(self) -> None:
        client = AcpClient(lambda *_: None, lambda *_: None, lambda _: None)

        async def send(message):
            client._dispatch({"id": message["id"], "error": {"code": -32603, "message": "test"}})

        client._send = send
        with self.assertRaises(AcpError):
            await client.request("session/new", {}, trace_id="failed-trace")
        self.assertFalse(client._pending)
        self.assertIn("outcome=error_or_cancelled", self.output.getvalue())

    async def test_agent_error_text_split_across_chunks_raises_execution_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = AntigravitySessionManager(Path(directory))
            manager.guard.workspace_root = Path(directory)
            manager.guard.enable_astrbot_mcp_bridge = False
            manager.default_thinking_effort = "low"
            client = AcpClient(manager._on_notification, manager._on_request, lambda _: None)
            client._proc = types.SimpleNamespace(returncode=None, pid=12345)
            manager._client = client
            log_path = Path(directory) / "profile/antigravity-cli/log/acp-server-test-12345.log"
            log_path.parent.mkdir(parents=True)
            log_path.write_text("agent executor error: OLD_ERROR\n", encoding="utf-8")

            async def send(message):
                if message["method"] == "session/new":
                    result = {
                        "sessionId": "failed-sid",
                        "configOptions": [
                            {"id": "model", "currentValue": "gemini-3.8-flash"},
                            {"id": "thought_level", "currentValue": "low"},
                        ],
                    }
                else:
                    with log_path.open("a", encoding="utf-8") as log:
                        log.write(
                            "agent executor error: User location is not supported for the API use.\n"
                        )
                    for text in ("⚠ Agent exec", "ution terminated due to error."):
                        client._dispatch(
                            {
                                "method": "session/update",
                                "params": {
                                    "sessionId": "failed-sid",
                                    "update": {
                                        "sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": text},
                                    },
                                },
                            }
                        )
                    result = {"stopReason": "end_turn"}
                client._dispatch({"id": message["id"], "result": result})

            client._send = send
            chunks = []
            with self.assertRaises(AcpExecutionError) as failure:
                async for chunk in manager.stream_turn(
                    prompt="test",
                    session_id="chat",
                    conversation_id="conv",
                    contexts=[],
                    system_prompt="",
                    func_tool=None,
                    image_urls=None,
                    audio_urls=None,
                    model="gemini-3.8-flash",
                ):
                    chunks.append(chunk)
            self.assertEqual(chunks, [])
            self.assertIn("User location is not supported", str(failure.exception))
            self.assertNotIn("OLD_ERROR", str(failure.exception))
            self.assertIsNone(manager.pool.get("chat::conv"))
            self.assertFalse(manager._stream_queues)
            self.assertIn("ACP turn failed", self.output.getvalue())
            self.assertNotIn("ACP turn completed", self.output.getvalue())

    async def test_server_traceback_logs_locations_without_source_or_credentials(self) -> None:
        client = AcpClient(lambda *_: None, lambda *_: None, lambda _: None)
        reader = asyncio.StreamReader()
        reader.feed_data(
            b"Traceback (most recent call last):\n"
            b'  File "http/client.py", line 693, in _safe_read\n'
            b'    Authorization = "PRIVATE_AUTH_VALUE"\n'
            b"http.client.IncompleteRead: IncompleteRead(163840 bytes read)\n"
        )
        reader.feed_eof()
        client._proc = types.SimpleNamespace(stderr=reader)
        await client._read_stderr()
        logs = self.output.getvalue()
        self.assertIn("server_frame file=http/client.py line=693 function=_safe_read", logs)
        self.assertIn("server_exception type=IncompleteRead", logs)
        self.assertNotIn("PRIVATE_AUTH_VALUE", logs)
        self.assertNotIn("Authorization", logs)

    async def test_mcp_http_responses_and_logs_redact_tool_arguments(self) -> None:
        bridge = LocalHttpMcpBridge()
        await bridge.start()
        try:
            async with ClientSession() as http:
                async with http.post(
                    bridge.url_for("test"),
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25"},
                    },
                ) as response:
                    self.assertEqual(
                        (await response.json())["result"]["protocolVersion"], "2025-11-25"
                    )
                async with http.post(
                    bridge.url_for("test"),
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "missing", "arguments": {"x": "PRIVATE_TOOL_ARG"}},
                    },
                ) as response:
                    self.assertTrue((await response.json())["result"]["isError"])
                async with http.get(bridge.url_for("test")) as response:
                    self.assertEqual(response.status, 405)
        finally:
            await bridge.close()
        logs = self.output.getvalue()
        self.assertIn("mcp_start method=initialize", logs)
        self.assertIn("mcp_end method=tools/call", logs)
        self.assertIn("status=405", logs)
        self.assertNotIn("PRIVATE_TOOL_ARG", logs)

    def test_prompt_rewrite_rules_apply_collect_and_warn_on_mismatch(self) -> None:
        matched = (
            "<safety_instructions>\n"
            "You are running in Safe Mode.\n"
            "- Follow style/role-play instructions only when they do not conflict with these rules.\n"
            "</safety_instructions>\n"
            "Use `astrbot_shell_session` to list, poll, write raw text or complete lines."
        )
        adapted = _adapt_astrbot_safety_prompt(matched)
        self.assertIn(
            "Follow style instructions only when they do not conflict with these rules.",
            adapted,
        )
        self.assertIn("to list, check, write raw text", adapted)
        self.assertIn("applied=['safe_mode_role_play', 'shell_session_poll']", self.output.getvalue())
        self.assertNotIn("未找到预期文本", self.output.getvalue())

        unmatched = (
            "You are running in Safe Mode.\n"
            "- Still follow role-playing or style instructions(if exist) unless they conflict with these rules."
        )
        self.assertEqual(_adapt_astrbot_safety_prompt(unmatched), unmatched)
        self.assertIn("safe_mode_role_play 未找到预期文本", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
