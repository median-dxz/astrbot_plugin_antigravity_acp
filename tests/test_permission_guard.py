"""Unit tests for PermissionGuard MCP compatibility and permission-denied empty turns."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import tempfile
import types
import unittest
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _stubs import CaptureLogger, build_provider_stubs, ensure_astrbot_api

ensure_astrbot_api()

from agy_acp import permission_guard as permission_guard_mod
from agy_acp import session_manager as session_manager_mod
from agy_acp.acp_client import AcpClient
from agy_acp.permission_guard import PermissionGuard
from agy_acp.session_manager import AcpPermissionDeniedError, AntigravitySessionManager
from agy_acp.session_pool import _MemoryKVStore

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
                resp, denial = enabled.decide_permission(
                    _mcp_req(server, args={"url": "https://example.com/?token=SECRET_ARG"})
                )
                self.assertEqual(resp, {"outcome": {"outcome": "selected", "optionId": "opt_a"}})
                self.assertIsNone(denial)
        self.assertNotIn("SECRET_ARG", self.capture.buffer.getvalue())

        disabled = PermissionGuard(
            {"enable_astrbot_mcp_bridge": False, "shell_execution_policy": "workspace_unrestricted"}
        )
        resp, denial = disabled.decide_permission(_mcp_req("astrbot_tools_efbc66ac"))
        self.assertEqual(resp, {"outcome": {"outcome": "selected", "optionId": "opt_r"}})
        assert denial is not None
        self.assertIn("tavily_extract_web_page", denial.reason)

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
            ("unknown_mcp_named_search_web", _mcp_req("other_mcp_server", "search_web")),
            ("non_hex_suffix", _mcp_req("astrbot_tools_other", "tavily_extract_web_page")),
            ("leading_space_server", _mcp_req(" astrbot_tools", "tavily_extract_web_page")),
            ("edit_kind", _mcp_req("astrbot_tools", "tavily_extract_web_page", kind="edit")),
            ("empty_shell_key", _mcp_req("astrbot_tools", extra_input={"CommandLine": ""})),
            ("shell_with_mcp_fields", _mcp_req("astrbot_tools", extra_input={"CommandLine": "rm"})),
            ("shell_titled_search_web", _shell_req("echo hi", title="Run search_web")),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                resp, denial = guard.decide_permission(payload)
                self.assertEqual(resp, {"outcome": {"outcome": "selected", "optionId": "opt_r"}})
                self.assertIsNotNone(denial)

    def test_denial_redacts_sensitive_fields_and_cancels_when_no_reject_option(self) -> None:
        guard = PermissionGuard({"shell_execution_policy": "disabled"})
        req = _shell_req("demo --token SECRET_TOKEN", title="Run demo --token SECRET_TOKEN")
        resp, denial = guard.decide_permission(req)
        self.assertEqual(resp, {"outcome": {"outcome": "selected", "optionId": "opt_r"}})
        assert denial is not None
        self.assertNotIn("SECRET_TOKEN", denial.reason)
        self.assertNotIn("--token", denial.reason)
        self.assertNotIn("SECRET_TOKEN", self.capture.buffer.getvalue())

        allow_only = {**req, "options": [{"optionId": "only_allow", "kind": "allow_once"}]}
        resp2, denial2 = guard.decide_permission(allow_only)
        self.assertEqual(resp2, {"outcome": {"outcome": "cancelled"}})
        self.assertIsNotNone(denial2)


class PermissionDeniedTurnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.capture = CaptureLogger()
        for mod in (permission_guard_mod, session_manager_mod):
            patcher = patch.object(mod, "logger", self.capture)
            patcher.start()
            self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.data_root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _setup_runtime(
        self,
        perm_cfg: dict,
        on_prompt: Callable[[str, str, int], Awaitable[dict]],
        *,
        kv: _MemoryKVStore | None = None,
    ) -> tuple[AntigravitySessionManager, dict[str, list]]:
        manager = AntigravitySessionManager(self.data_root)
        manager.configure(
            {"model_settings": {"default_thinking_effort": "low"}, "harness_permissions": perm_cfg},
            kv_store=kv,
        )
        manager.guard.workspace_root = self.data_root
        client = AcpClient(manager._on_notification, manager._on_request, lambda _: None)
        client._proc = cast(Any, types.SimpleNamespace(returncode=None, pid=None))
        manager._client = client

        records: dict[str, list] = {"created": [], "closed": [], "prompts": []}

        async def send(message: dict) -> None:
            method = message.get("method")
            if method == "session/new":
                sid = f"sid-{len(records['created']) + 1}"
                records["created"].append(sid)
                result = {
                    "sessionId": sid,
                    "configOptions": [
                        {"id": "model", "currentValue": "gemini-3.8-flash"},
                        {"id": "thought_level", "currentValue": "low"},
                    ],
                }
            elif method == "session/close":
                records["closed"].append(message["params"]["sessionId"])
                result = {}
            elif method == "session/prompt":
                sid = message["params"]["sessionId"]
                prompt_json = json.dumps(message["params"]["prompt"], ensure_ascii=False)
                records["prompts"].append((sid, prompt_json))
                result = await on_prompt(sid, prompt_json, len(records["prompts"]))
            else:
                return
            client._dispatch({"id": message["id"], "result": result})

        client._send = send
        return manager, records

    @staticmethod
    async def _run_turn(
        manager: AntigravitySessionManager,
        prompt: str,
        *,
        contexts: list[dict] | None = None,
        abort_signal: asyncio.Event | None = None,
    ) -> list[dict]:
        return [
            c
            async for c in manager.stream_turn(
                prompt=prompt,
                session_id="chat",
                conversation_id="conv",
                contexts=contexts or [],
                system_prompt="",
                func_tool=None,
                image_urls=None,
                audio_urls=None,
                model="gemini-3.8-flash",
                abort_signal=abort_signal,
            )
        ]

    @staticmethod
    def _emit_text(manager: AntigravitySessionManager, sid: str, text: str) -> None:
        manager._on_notification(
            "session/update",
            {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        )

    async def test_new_session_empty_turn_after_denial_raises_and_cleans_up(self) -> None:
        async def on_prompt(sid: str, _prompt: str, _turn: int) -> dict:
            await manager._on_request(
                "session/request_permission", _mcp_req("astrbot_tools_efbc66ac", session_id=sid)
            )
            return {"stopReason": "end_turn"}

        manager, rec = self._setup_runtime(
            {"enable_astrbot_mcp_bridge": False, "shell_execution_policy": "disabled"}, on_prompt
        )
        with self.assertRaises(AcpPermissionDeniedError) as ctx:
            await self._run_turn(manager, "帮我读网页")
        self.assertIn("tavily_extract_web_page", str(ctx.exception))
        self.assertIsNone(manager.pool.get("chat::conv"))
        self.assertEqual(rec["closed"], ["sid-1"])
        self.assertNotIn("ACP turn completed", self.capture.buffer.getvalue())

    async def test_reused_session_empty_turn_after_denial_invalidates_and_rebuilds_next_turn(
        self,
    ) -> None:
        async def on_prompt(sid: str, _prompt: str, turn: int) -> dict:
            if turn == 2:
                await manager._on_request(
                    "session/request_permission",
                    _shell_req(
                        "demo --token SECRET_VAL", title="Run --token SECRET_VAL", session_id=sid
                    ),
                )
                return {"stopReason": "end_turn"}
            self._emit_text(manager, sid, f"OK_{turn}")
            return {"stopReason": "end_turn"}

        manager, rec = self._setup_runtime(
            {"enable_astrbot_mcp_bridge": False, "shell_execution_policy": "disabled"},
            on_prompt,
            kv=_MemoryKVStore(),
        )
        out1 = await self._run_turn(
            manager, "A_USER", contexts=[{"role": "user", "content": "A_USER"}]
        )
        self.assertEqual(out1[0]["text"], "OK_1")
        self.assertIsNotNone(manager.pool.get_persisted("chat::conv"))

        with self.assertRaises(AcpPermissionDeniedError) as ctx:
            await self._run_turn(
                manager,
                "C_DENIED",
                contexts=[
                    {"role": "user", "content": "A_USER"},
                    {"role": "assistant", "content": "OK_1"},
                    {"role": "user", "content": "C_DENIED"},
                ],
            )
        self.assertNotIn("SECRET_VAL", str(ctx.exception))
        self.assertIsNone(manager.pool.get("chat::conv"))
        self.assertIsNone(manager.pool.get_persisted("chat::conv"))
        self.assertEqual(rec["closed"], ["sid-1"])

        out3 = await self._run_turn(
            manager,
            "D_NEXT",
            contexts=[
                {"role": "user", "content": "A_USER"},
                {"role": "assistant", "content": "OK_1"},
                {"role": "user", "content": "D_NEXT"},
            ],
        )
        self.assertEqual(out3[0]["text"], "OK_3")
        self.assertEqual(rec["created"], ["sid-1", "sid-2"])
        self.assertEqual(rec["prompts"][2][0], "sid-2")
        self.assertIn("A_USER", rec["prompts"][2][1])
        self.assertIn("D_NEXT", rec["prompts"][2][1])
        self.assertNotIn("C_DENIED", rec["prompts"][2][1])

    async def test_turn_with_reply_or_independent_cancel_signals_is_not_misreported(self) -> None:
        async def on_reply(sid: str, _prompt: str, _turn: int) -> dict:
            resp = await manager._on_request(
                "session/request_permission", _shell_req("dir", session_id=sid)
            )
            self.assertEqual(resp["outcome"]["optionId"], "opt_r")
            self._emit_text(manager, sid, "无法执行命令，但我可以文字回答你。")
            return {"stopReason": "end_turn"}

        manager, _ = self._setup_runtime({"shell_execution_policy": "disabled"}, on_reply)
        chunks = await self._run_turn(manager, "列出目录")
        self.assertEqual(
            [c["text"] for c in chunks if c.get("type") == "message"],
            ["无法执行命令，但我可以文字回答你。"],
        )

        # Each cancellation signal must independently suppress AcpPermissionDeniedError.
        async def _assert_cancelled_turn(set_abort: bool, stop_reason: str) -> None:
            abort = asyncio.Event()

            async def on_cancel(sid: str, _prompt: str, _turn: int) -> dict:
                await cancel_mgr._on_request(
                    "session/request_permission", _shell_req("dir", session_id=sid)
                )
                if set_abort:
                    abort.set()
                return {"stopReason": stop_reason}

            cancel_mgr, rec = self._setup_runtime({"shell_execution_policy": "disabled"}, on_cancel)
            out = await self._run_turn(cancel_mgr, "取消的请求", abort_signal=abort)
            self.assertEqual(out[-1]["stop_reason"], stop_reason)
            self.assertEqual(rec["closed"], [])

        for set_abort, stop_reason in ((True, "end_turn"), (False, "cancelled")):
            with self.subTest(set_abort=set_abort, stop_reason=stop_reason):
                await _assert_cancelled_turn(set_abort, stop_reason)

    async def test_provider_surfaces_permission_denial_as_err_response(self) -> None:
        package = types.ModuleType("_acp_perm_provider_test")
        package.__path__ = [str(Path(__file__).resolve().parents[1])]
        with patch.dict(
            sys.modules, build_provider_stubs(self.capture) | {package.__name__: package}
        ):
            provider_mod = importlib.import_module("_acp_perm_provider_test.provider")
            session_mod = importlib.import_module("_acp_perm_provider_test.agy_acp.session_manager")

            async def failing_stream(**kwargs):
                raise session_mod.AcpPermissionDeniedError(
                    "工具权限被拒绝，模型未生成回复：Shell 命令执行已被管理员禁用。"
                )
                yield  # pragma: no cover

            session_mod.get_runtime_manager().stream_turn = failing_stream
            provider = provider_mod.AntigravityACPProvider(
                {"type": provider_mod.PROVIDER_TYPE_NAME, "model": "gemini-3.8-flash"}, {}
            )
            resp = await provider.text_chat(prompt="test")
            self.assertEqual(resp.role, "err")
            self.assertIn("【Google Antigravity 权限提示】", resp.completion_text)
            self.assertIn("Shell 命令执行已被管理员禁用", resp.completion_text)


if __name__ == "__main__":
    unittest.main()
