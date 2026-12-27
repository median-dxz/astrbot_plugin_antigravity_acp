"""Offline unit tests for session runtime lifecycle, config synchronization, and warm pooling."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _stubs import build_provider_stubs, ensure_astrbot_api

api = ensure_astrbot_api()

from agy_acp import prompt_builder
from agy_acp import session_manager as module
from agy_acp.acp_client import AcpClient, AcpError, AcpProcessExited
from agy_acp.session_manager import (
    AcpAuthenticationRequiredError,
    AcpIncompatibleVersionError,
    AntigravitySessionManager,
)
from agy_acp.session_pool import SessionEntry, SessionPool, _MemoryKVStore, check_history_sync


def config(model: str = "gemini-3.8-flash", thinking: str = "low") -> dict:
    return {
        "configOptions": [
            {"id": "model", "currentValue": model},
            {"id": "thinking_level", "currentValue": thinking},
        ]
    }


def _fake_client(**kwargs: Any) -> Any:
    return types.SimpleNamespace(**kwargs)


async def _noop_request(*_: Any) -> Any:
    return None


def entry(model: str = "gemini-3.8-flash", thinking: str = "high") -> SessionEntry:
    return SessionEntry("chat", "sid-1", "conv", "", 0, "", model=model, thinking_level=thinking)


class SessionRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_model_is_required_before_starting_acp(self) -> None:
        manager = AntigravitySessionManager(self.data_root)
        manager.ensure_started = AsyncMock()
        with self.assertRaisesRegex(ValueError, "AstrBot 未指定模型"):
            _ = [
                chunk
                async for chunk in manager.stream_turn(
                    prompt="hello",
                    session_id="chat",
                    conversation_id="conv",
                    contexts=[],
                    system_prompt="",
                    func_tool=None,
                    image_urls=None,
                    audio_urls=None,
                    model=None,
                )
            ]
        manager.ensure_started.assert_not_awaited()

    async def test_default_thinking_only_applies_without_request_override(self) -> None:
        for override, expected in [(None, "medium"), ("xhigh", "xhigh"), ("max", "max")]:
            with self.subTest(override=override):
                manager = AntigravitySessionManager(self.data_root)
                manager.configure({"model_settings": {"default_thinking_effort": "medium"}})
                manager.ensure_started = AsyncMock(return_value=object())
                manager._acquire_persistent_session = AsyncMock(
                    return_value=(entry(), "created")
                )
                manager._apply_model_and_thinking = AsyncMock(side_effect=RuntimeError("captured"))
                with self.assertRaisesRegex(RuntimeError, "captured"):
                    _ = [
                        chunk
                        async for chunk in manager.stream_turn(
                            prompt="hello",
                            session_id="chat",
                            conversation_id="conv",
                            contexts=[],
                            system_prompt="",
                            func_tool=None,
                            image_urls=None,
                            audio_urls=None,
                            model="chosen-model",
                            thinking_effort=override,
                        )
                    ]
                assert manager._apply_model_and_thinking.await_args is not None
                args = manager._apply_model_and_thinking.await_args.args
                self.assertEqual(args[2:], ("chosen-model", expected))

    async def test_login_check_uses_native_acp_rpc_and_detects_unauthenticated_state(self) -> None:
        manager = AntigravitySessionManager(self.data_root)
        manager.tier_info = {}
        client = _fake_client(
            running=True,
            request=AsyncMock(
                side_effect=AcpError("session/new", {"code": -32000, "message": "Sign in required"})
            ),
        )
        manager._client = client
        manager.last_auth_url = "https://accounts.google.com/test-auth"
        result = await manager.check_login()
        self.assertFalse(result.authenticated)
        self.assertEqual(result.error_code, -32000)
        self.assertEqual(result.auth_url, "https://accounts.google.com/test-auth")

        manager.tier_info = {"name": "Google AI Pro"}
        res2 = await manager.check_login()
        self.assertTrue(res2.authenticated)
        self.assertEqual(res2.tier_name, "Google AI Pro")
        self.assertIsNone(res2.error_code)

    async def test_unload_rejects_new_startup_while_old_warmup_is_still_closing(self) -> None:
        manager = AntigravitySessionManager(self.data_root)
        started = asyncio.Event()
        cancelling = asyncio.Event()
        release = asyncio.Event()

        async def warmup() -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelling.set()
                await release.wait()
                raise

        manager.warmup_ephemeral = warmup
        manager.start_warmup()
        await started.wait()
        shutdown = asyncio.create_task(manager.shutdown())
        await cancelling.wait()
        with self.assertRaises(RuntimeError):
            await manager.ensure_started()
        release.set()
        await shutdown
        self.assertIsNone(manager._warmup_task)

    async def test_existing_provider_and_reloaded_plugin_share_one_runtime(self) -> None:
        """Verify hot-reload resolves retained Provider instances to the reloaded runtime."""

        class StarBase:
            def __init__(self, context):
                self.context = context

        def identity(*args, **kwargs):
            return lambda value: value

        def command_group(*args, **kwargs):
            def decorate(fn):
                fn.command = identity
                return fn

            return decorate

        stubs = build_provider_stubs(api.logger)
        stubs["astrbot.api"].__dict__.update({"AstrBotConfig": dict, "FunctionTool": object})
        setattr(stubs["astrbot.api.provider"], "ProviderRequest", object)  # noqa: B010
        star_mod = types.ModuleType("astrbot.api.star")
        star_mod.__dict__.update(
            {
                "Star": StarBase,
                "Context": object,
                "StarTools": types.SimpleNamespace(
                    get_data_dir=staticmethod(
                        lambda plugin_name="astrbot_plugin_antigravity_acp": self.data_root
                    )
                ),
            }
        )
        event_mod = types.ModuleType("astrbot.api.event")
        event_mod.__dict__.update(
            {
                "AstrMessageEvent": object,
                "MessageEventResult": object,
                "filter": types.SimpleNamespace(
                    on_llm_request=identity,
                    command_group=command_group,
                    permission_type=identity,
                    PermissionType=types.SimpleNamespace(ADMIN="admin"),
                ),
            }
        )
        stubs["astrbot.api.star"] = star_mod
        stubs["astrbot.api.event"] = event_mod

        package = types.ModuleType("_acp_reload_test")
        package.__path__ = [str(Path(__file__).resolve().parents[1])]
        with patch.dict(sys.modules, stubs | {package.__name__: package}):
            old_main = importlib.import_module("_acp_reload_test.main")
            old_provider_module = importlib.import_module("_acp_reload_test.provider")
            old_runtime = old_main.get_runtime_manager()
            provider = old_provider_module.AntigravityACPProvider(
                {"type": old_provider_module.PROVIDER_TYPE_NAME, "model": "gemini-3.8-flash"}, {}
            )
            for name in list(sys.modules):
                if name.startswith("_acp_reload_test."):
                    del sys.modules[name]
            new_main = importlib.import_module("_acp_reload_test.main")
            new_runtime = new_main.get_runtime_manager()
            self.assertIsNot(old_runtime, new_runtime)
            new_runtime.warmup_ephemeral = AsyncMock()
            new_runtime.shutdown = AsyncMock()
            called = []

            async def old_stream(**kwargs):
                called.append("old")
                yield {"type": "message", "text": "WRONG"}

            async def new_stream(**kwargs):
                called.append("new")
                yield {"type": "message", "text": "PONG"}
                yield {"type": "final", "usage": None}

            old_runtime.stream_turn = old_stream
            new_runtime.stream_turn = new_stream
            context = types.SimpleNamespace(get_using_provider=lambda _: provider)
            plugin = new_main.AntigravityACPPlugin(context)
            await asyncio.sleep(0)
            self.assertIs(plugin.runtime, new_runtime)
            self.assertTrue(
                plugin._is_using_antigravity_provider(
                    types.SimpleNamespace(unified_msg_origin="chat")
                )
            )
            output = [response async for response in provider.text_chat_stream(prompt="test")]
            self.assertEqual(called, ["new"])
            self.assertEqual(output[-1].completion_text, "PONG")
            self.assertTrue(output[0].is_chunk)
            new_runtime.warmup_ephemeral.assert_awaited_once()
            await plugin.terminate()
            new_runtime.shutdown.assert_awaited_once()

    async def test_cancelled_startup_closes_unpublished_client(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = AntigravitySessionManager(Path(directory))
            manager.guard.workspace_root = Path(directory)
            manager.mcp_bridge.start = AsyncMock()
            started = asyncio.Event()

            async def request(*args, **kwargs):
                started.set()
                await asyncio.Event().wait()

            client = types.SimpleNamespace(
                start=AsyncMock(), close=AsyncMock(), running=True, request=request
            )
            with (
                patch.object(module, "AcpClient", return_value=client),
                patch.object(module.installer, "resolve_command", return_value=Path("agy")),
            ):
                task = asyncio.create_task(manager.ensure_started())
                await started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            client.close.assert_awaited_once()
            self.assertIsNone(manager._client)

            # Late response to a cancelled request should not break the dispatcher
            dispatcher_client = AcpClient(lambda *_: None, _noop_request, lambda _: None)
            sent = []

            async def send(message: dict[str, Any]) -> None:
                sent.append(message)

            dispatcher_client._send = send
            init_task = asyncio.create_task(dispatcher_client.request("initialize", {}))
            await asyncio.sleep(0)
            init_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await init_task
            dispatcher_client._dispatch({"id": sent[0]["id"], "result": {}})
            self.assertEqual(dispatcher_client._pending, {})

    async def test_getter_held_by_old_provider_resolves_reimported_runtime(self) -> None:
        getter = getattr(module, "get_runtime_manager", lambda: module.runtime_manager)
        with patch.dict(sys.modules):
            del sys.modules[module.__name__]
            reloaded = importlib.import_module(module.__name__)
            self.assertIsNot(module.runtime_manager, reloaded.runtime_manager)
            self.assertIs(getter(), reloaded.runtime_manager)

    async def test_model_and_thinking_writes_are_sequential(self) -> None:
        manager = AntigravitySessionManager(self.data_root)
        state = {"model": "old-model", "thinking": "high"}
        active = 0
        maximum = 0

        async def request(method, params, **kwargs):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            selected_thinking = (
                state["thinking"] if params["configId"] == "model" else params["value"]
            )
            await asyncio.sleep(0.01 if params["configId"] == "model" else 0.001)
            if params["configId"] == "model":
                state["model"] = params["value"]
            state["thinking"] = selected_thinking
            active -= 1
            return config(state["model"], state["thinking"])

        session = entry(model="old-model")
        await manager._apply_model_and_thinking(
            _fake_client(request=request), session, "gemini-3.8-flash", "low"
        )
        self.assertEqual(maximum, 1)
        self.assertEqual(state["thinking"], "low")
        self.assertEqual(session.thinking_level, state["thinking"])

    async def test_model_response_can_reset_thinking_so_it_must_be_read_before_next_write(
        self,
    ) -> None:
        manager = AntigravitySessionManager(self.data_root)
        calls = []

        async def request(method, params, **kwargs):
            calls.append(params["configId"])
            return config("gemini-4-argon", "high" if params["configId"] == "model" else "low")

        session = entry(thinking="low")
        await manager._apply_model_and_thinking(
            _fake_client(request=request), session, "gemini-4-argon", "low"
        )
        self.assertEqual(calls, ["model", "thinking_level"])
        self.assertEqual(session.thinking_level, "low")

    async def test_ignored_thinking_value_is_not_cached_as_success(self) -> None:
        manager = AntigravitySessionManager(self.data_root)
        client = _fake_client(request=AsyncMock(return_value=config(thinking="high")))
        session = entry()
        with self.assertRaises(RuntimeError):
            await manager._apply_model_and_thinking(client, session, "gemini-3.8-flash", "low")
        self.assertEqual(session.thinking_level, "high")

    async def test_config_rpc_errors_propagate(self) -> None:
        manager = AntigravitySessionManager(self.data_root)
        client = _fake_client(
            request=AsyncMock(
                side_effect=AcpError(
                    "session/set_config_option", {"code": -32602, "message": "unsupported"}
                )
            )
        )
        with self.assertRaises(AcpError):
            await manager._apply_model_and_thinking(client, entry(), "gemini-3.8-flash", "low")

    async def test_new_session_records_initial_config_and_excludes_history_from_system_prompt(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = AntigravitySessionManager(Path(directory))
            manager.guard.workspace_root = Path(directory)
            manager.guard.enable_astrbot_mcp_bridge = False
            manager.default_thinking_effort = "low"
            client = _fake_client(
                running=True,
                request=AsyncMock(return_value={"sessionId": "sid-1", **config(thinking="high")}),
            )
            manager._client = client
            history = [{"role": "user", "content": "SECRET_HISTORY_SHOULD_NOT_IN_SYSPROMPT"}]
            session = await manager._create_acp_session(
                "chat::conv", "conv", "PERSONA_MARK", history
            )
            self.assertEqual((session.model, session.thinking_level), ("gemini-3.8-flash", "high"))
            self.assertEqual([c.args[0] for c in client.request.call_args_list], ["session/new"])
            sent_payload = client.request.await_args.args[1]
            sys_append = sent_payload["_meta"]["antigravity"]["systemPrompt"]["append"]
            self.assertIn("PERSONA_MARK", sys_append)
            self.assertNotIn("SECRET_HISTORY_SHOULD_NOT_IN_SYSPROMPT", sys_append)

    async def test_kv_persistence_and_cross_restart_resume_rebinds_mcp_and_resyncs_model(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            kv = _MemoryKVStore()
            # --- Process 1: create session and run Turn 1 ---
            m1 = AntigravitySessionManager(Path(directory))
            m1.configure({}, kv_store=kv)
            m1.guard.workspace_root = Path(directory)
            m1.default_thinking_effort = "low"

            async def req1(method, params, **kwargs):
                if method == "session/new":
                    return {"sessionId": "sid-persist-1", **config("gemini-3.8-flash", "low")}
                m1._on_notification(
                    "session/update",
                    {
                        "sessionId": "sid-persist-1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "REPLY_1"},
                        },
                    },
                )
                return {"usage": {}, "stopReason": "end_turn"}

            m1._client = _fake_client(running=True, request=req1)
            await m1.mcp_bridge.start()
            try:
                out1 = [
                    c
                    async for c in m1.stream_turn(
                        prompt="hello",
                        session_id="chat",
                        conversation_id="conv-1",
                        contexts=[
                            {"role": "system", "content": "PERSONA_1"},
                            {"role": "user", "content": "hello"},
                        ],
                        system_prompt=None,
                        func_tool=None,
                        image_urls=None,
                        audio_urls=None,
                        model="gemini-3.8-flash",
                    )
                ]
                self.assertEqual(out1[0]["text"], "REPLY_1")
            finally:
                await m1.mcp_bridge.close()

            # --- Process 2: new manager instance with same KV store, new MCP port ---
            m2 = AntigravitySessionManager(Path(directory))
            m2.configure({}, kv_store=kv)
            m2.guard.workspace_root = Path(directory)
            m2.default_thinking_effort = "low"
            sent2 = []

            async def req2(method, params, **kwargs):
                sent2.append((method, params))
                if method == "session/resume":
                    # Simulate agy resetting configOptions to default model on resume
                    return {"sessionId": "sid-persist-1", **config("gemini-4-neon", "high")}
                if method == "session/set_config_option":
                    if params["configId"] == "model":
                        return config("gemini-3.8-flash", "high")
                    return config("gemini-3.8-flash", params["value"])
                m2._on_notification(
                    "session/update",
                    {
                        "sessionId": "sid-persist-1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "REPLY_2"},
                        },
                    },
                )
                return {"usage": {}, "stopReason": "end_turn"}

            m2._client = _fake_client(running=True, request=req2)
            await m2.mcp_bridge.start()
            try:
                out2 = [
                    c
                    async for c in m2.stream_turn(
                        prompt="follow up",
                        session_id="chat",
                        conversation_id="conv-1",
                        contexts=[
                            {"role": "system", "content": "PERSONA_1\nNEW_MEMORY"},
                            {"role": "user", "content": "hello"},
                            {"role": "assistant", "content": "REPLY_1"},
                            {"role": "user", "content": "follow up"},
                        ],
                        system_prompt=None,
                        func_tool=None,
                        image_urls=None,
                        audio_urls=None,
                        model="gemini-3.8-flash",
                    )
                ]
                self.assertEqual(out2[0]["text"], "REPLY_2")
                methods = [m for m, _ in sent2]
                self.assertEqual(
                    methods,
                    [
                        "session/resume",
                        "session/set_config_option",
                        "session/set_config_option",
                        "session/prompt",
                    ],
                )
                resume_params = sent2[0][1]
                self.assertEqual(resume_params["sessionId"], "sid-persist-1")
                self.assertIn(f":{m2.mcp_bridge.port}/mcp", resume_params["mcpServers"][0]["url"])
                prompt_text = json.dumps(sent2[-1][1], ensure_ascii=False)
                self.assertIn("NEW_MEMORY", prompt_text)
                self.assertNotIn("PERSONA_1", prompt_text)
            finally:
                await m2.mcp_bridge.close()

    async def test_resume_minus_32002_falls_back_to_new_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            kv = _MemoryKVStore()
            pool = SessionPool(kv)
            prev_history = [
                {"role": "user", "content": "u1"},
                {"role": "assistant", "content": "a1"},
            ]
            await pool.save_entry(
                SessionEntry(
                    "chat::conv",
                    "missing-sid",
                    "conv",
                    "SYS",
                    len(prev_history),
                    prompt_builder.history_head_hash(prev_history),
                    prompt_builder.history_tail_hash(prev_history),
                    turn_count=1,
                )
            )
            manager = AntigravitySessionManager(Path(directory))
            manager.configure({}, kv_store=kv)
            manager.guard.workspace_root = Path(directory)
            manager.guard.enable_astrbot_mcp_bridge = False
            manager.default_thinking_effort = "low"
            calls = []

            async def req(method, params, **kwargs):
                calls.append(method)
                if method == "session/resume":
                    raise AcpError("session/resume", {"code": -32002, "message": "not found"})
                if method == "session/new":
                    return {"sessionId": "fresh-sid", **config("gemini-3.8-flash", "low")}
                manager._on_notification(
                    "session/update",
                    {
                        "sessionId": "fresh-sid",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "FRESH_OK"},
                        },
                    },
                )
                return {"usage": {}, "stopReason": "end_turn"}

            manager._client = _fake_client(running=True, request=req)
            out = [
                c
                async for c in manager.stream_turn(
                    prompt="hi",
                    session_id="chat",
                    conversation_id="conv",
                    contexts=[
                        *prev_history,
                        {"role": "user", "content": "u2"},
                        {"role": "assistant", "content": "a2"},
                        {"role": "user", "content": "hi"},
                    ],
                    system_prompt="SYS",
                    func_tool=None,
                    image_urls=None,
                    audio_urls=None,
                    model="gemini-3.8-flash",
                )
            ]
            self.assertEqual(out[0]["text"], "FRESH_OK")
            self.assertEqual(calls, ["session/resume", "session/new", "session/prompt"])
            resumed = manager.pool.get("chat::conv")
            assert resumed is not None
            self.assertEqual(resumed.acp_session_id, "fresh-sid")

    def test_history_sync_detection_covers_clear_shorten_head_change_and_revert(self) -> None:
        h = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
        ]
        e = SessionEntry(
            session_key="k",
            acp_session_id="sid",
            conversation_id="c1",
            baseline_system_prompt="",
            last_history_len=4,
            last_history_head_hash=prompt_builder.history_head_hash(h),
            last_history_tail_hash=prompt_builder.history_tail_hash(h),
            turn_count=2,
        )
        # Normal append
        h_next = [*h, {"role": "user", "content": "u3"}, {"role": "assistant", "content": "a3"}]
        self.assertEqual(check_history_sync(e, "c1", h_next), (True, "ok"))
        # Conversation changed
        self.assertEqual(check_history_sync(e, "c2", h_next)[0], False)
        # /clear
        self.assertEqual(check_history_sync(e, "c1", []), (False, "history_cleared"))
        # Shortened
        self.assertEqual(check_history_sync(e, "c1", h[:2]), (False, "history_shortened"))
        # Head changed (e.g. AstrBot summary compression replaced earlier rounds)
        h_comp = [
            {"role": "user", "content": "Our previous history conversation summary: ..."},
            {"role": "assistant", "content": "Acknowledged."},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
        ]
        self.assertEqual(check_history_sync(e, "c1", h_comp), (False, "history_head_changed"))
        # Reverted / repeated at exact same length and tail
        self.assertEqual(check_history_sync(e, "c1", h), (False, "history_reverted"))

    async def test_desync_closes_and_deletes_old_profile_files_with_traversal_guard(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = AntigravitySessionManager(root)
            manager.guard.workspace_root = root
            manager.guard.enable_astrbot_mcp_bridge = False
            manager.default_thinking_effort = "low"

            conv_dir = manager.app_data_root / "conversations"
            brain_dir = manager.app_data_root / "brain"
            conv_dir.mkdir(parents=True)
            (brain_dir / "old-sid-1").mkdir(parents=True)
            (brain_dir / "old-sid-1" / "step.txt").write_text("x", encoding="utf-8")
            for ext in (".db", ".db-wal", ".db-shm"):
                (conv_dir / f"old-sid-1{ext}").write_text("x", encoding="utf-8")

            outside = root / "must_not_delete.txt"
            outside.write_text("keep", encoding="utf-8")

            closed_sids = []

            async def req(method, params, **kwargs):
                if method == "session/close":
                    closed_sids.append(params["sessionId"])
                    return {}
                if method == "session/new":
                    return {"sessionId": "new-sid-2", **config("gemini-3.8-flash", "low")}
                manager._on_notification(
                    "session/update",
                    {
                        "sessionId": "new-sid-2",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "REBUILT"},
                        },
                    },
                )
                return {"usage": {}, "stopReason": "end_turn"}

            manager._client = _fake_client(running=True, request=req)
            # Unsafe path traversal ID must be rejected
            await manager._delete_acp_session("../../must_not_delete.txt")
            self.assertTrue(outside.exists())

            manager.pool.put(
                SessionEntry("chat::c1", "old-sid-1", "c1", "", 4, "h", "t", turn_count=2)
            )
            out = [
                c
                async for c in manager.stream_turn(
                    prompt="after clear",
                    session_id="chat",
                    conversation_id="c1",
                    contexts=[{"role": "user", "content": "after clear"}],
                    system_prompt="",
                    func_tool=None,
                    image_urls=None,
                    audio_urls=None,
                    model="gemini-3.8-flash",
                )
            ]
            self.assertEqual(out[0]["text"], "REBUILT")
            self.assertEqual(closed_sids, ["old-sid-1"])
            self.assertFalse((conv_dir / "old-sid-1.db").exists())
            self.assertFalse((brain_dir / "old-sid-1").exists())

    async def test_oversized_history_feeds_chunks_without_temp_compression_or_leaking_acks(
        self,
    ) -> None:
        """Oversized history feeds silent 100 KB chunks in one session for both persistent and ephemeral turns."""
        huge_history = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"MSG_{i}_" + ("汉" * 1500)}
            for i in range(50)
        ]
        for label, sid_arg, cid_arg in [
            ("persistent", "chat", "conv"),
            ("ephemeral", None, None),
        ]:
            with self.subTest(mode=label):
                manager = AntigravitySessionManager(self.data_root)
                manager.guard.workspace_root = self.data_root
                manager.guard.enable_astrbot_mcp_bridge = False
                manager.default_thinking_effort = "low"
                new_calls = []
                prompts = []

                async def req(method, params, **kwargs):
                    if method == "session/new":
                        new_calls.append(params)
                        return {"sessionId": "sid-chunk", **config("gemini-3.8-flash", "low")}
                    if method == "session/close":
                        return {}
                    prompts.append(json.dumps(params["prompt"], ensure_ascii=False))
                    reply = "FINAL_ANSWER" if "LATEST_QUESTION" in prompts[-1] else "OK"
                    manager._on_notification(
                        "session/update",
                        {
                            "sessionId": "sid-chunk",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": reply},
                            },
                        },
                    )
                    return {"usage": {}, "stopReason": "end_turn"}

                manager._client = _fake_client(running=True, request=req)
                out = [
                    c
                    async for c in manager.stream_turn(
                        prompt="LATEST_QUESTION",
                        session_id=sid_arg,
                        conversation_id=cid_arg,
                        contexts=[*huge_history, {"role": "user", "content": "LATEST_QUESTION"}],
                        system_prompt="PERSONA",
                        func_tool=None,
                        image_urls=None,
                        audio_urls=None,
                        model="gemini-3.8-flash",
                    )
                ]
                self.assertEqual(len(new_calls), 1)
                self.assertGreaterEqual(len(prompts), 3)
                self.assertIn("MSG_0_", prompts[0])
                self.assertIn("LATEST_QUESTION", prompts[-1])
                self.assertEqual(
                    [c["text"] for c in out if c.get("type") == "message"],
                    ["FINAL_ANSWER"],
                )

    def test_prompt_blocks_enforce_utf8_byte_budget_and_protect_current_user(self) -> None:
        huge_history = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"HIST_{i}_" + ("汉" * 2000)}
            for i in range(60)
        ]
        user_msg = {"role": "user", "content": "CRITICAL_USER_QUESTION_VERCEL"}
        prefix_chunks, final_history = prompt_builder.build_history_feed_chunks(
            huge_history,
            final_budget=prompt_builder.compute_history_budget(user_msg, "DYNAMIC_MEM"),
        )
        self.assertGreaterEqual(len(prefix_chunks), 2)
        for chunk in prefix_chunks:
            self.assertLessEqual(prompt_builder.utf8_len(chunk), prompt_builder.MAX_USER_MESSAGE_BYTES)
        blocks = prompt_builder.build_prompt_blocks(
            user_msg,
            "DYNAMIC_MEM",
            history_context=final_history,
        )
        total_bytes = sum(
            prompt_builder.utf8_len(b["text"]) for b in blocks if b.get("type") == "text"
        )
        self.assertLessEqual(total_bytes, prompt_builder.MAX_USER_MESSAGE_BYTES)
        joined = "\n".join(b["text"] for b in blocks if b.get("type") == "text")
        self.assertIn("CRITICAL_USER_QUESTION_VERCEL", joined)
        self.assertIn("DYNAMIC_MEM", joined)
        self.assertTrue(joined.endswith("CRITICAL_USER_QUESTION_VERCEL"))

    def test_oversized_single_history_entry_splits_without_truncating_tail(self) -> None:
        """A single >100 KB multibyte history entry splits across chunks without dropping its tail."""
        long_text = ("中文🔥" * 16_000) + "TRAILING_FACT_9911"
        prefix_chunks, final_history = prompt_builder.build_history_feed_chunks(
            [{"role": "assistant", "content": long_text}],
            final_budget=prompt_builder.compute_history_budget({"role": "user", "content": "q"}),
        )
        self.assertGreaterEqual(len(prefix_chunks), 1)
        for chunk in prefix_chunks:
            self.assertLessEqual(prompt_builder.utf8_len(chunk), prompt_builder.MAX_USER_MESSAGE_BYTES)
        self.assertIn("TRAILING_FACT_9911", final_history)
        self.assertNotIn("已截断", "\n".join([*prefix_chunks, final_history]))

    async def test_ephemeral_turns_are_isolated_and_cleaned_up(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = AntigravitySessionManager(Path(directory))
            manager.guard.workspace_root = Path(directory)
            manager.guard.enable_astrbot_mcp_bridge = False
            manager.default_thinking_effort = "low"
            created_sids = []
            closed_sids = []

            async def req(method, params, **kwargs):
                if method == "session/new":
                    sid = f"eph-{len(created_sids) + 1}"
                    created_sids.append(sid)
                    return {"sessionId": sid, **config("gemini-3.8-flash", "low")}
                if method == "session/close":
                    closed_sids.append(params["sessionId"])
                    return {}
                sid = params["sessionId"]
                manager._on_notification(
                    "session/update",
                    {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"OK:{sid}"},
                        },
                    },
                )
                return {"usage": {}, "stopReason": "end_turn"}

            manager._client = _fake_client(running=True, request=req)
            for idx in range(2):
                out = [
                    c
                    async for c in manager.stream_turn(
                        prompt=f"p{idx}",
                        session_id=None,
                        conversation_id=None,
                        contexts=[],
                        system_prompt="",
                        func_tool=None,
                        image_urls=None,
                        audio_urls=None,
                        model="gemini-3.8-flash",
                    )
                ]
                self.assertEqual(out[0]["text"], f"OK:eph-{idx + 1}")
            self.assertEqual(created_sids, ["eph-1", "eph-2"])
            self.assertEqual(closed_sids, ["eph-1", "eph-2"])
            self.assertEqual(len(manager.pool), 0)

    async def test_agy_compatibility_strict_block_and_degraded_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = AntigravitySessionManager(Path(directory))
            manager.guard.workspace_root = Path(directory)
            manager.mcp_bridge.start = AsyncMock()

            # 1. Version < 1.5.0 -> strict reject
            old_client = types.SimpleNamespace(
                start=AsyncMock(),
                close=AsyncMock(),
                running=True,
                stderr_tail=[],
                request=AsyncMock(
                    return_value={
                        "protocolVersion": 1,
                        "agentInfo": {"version": "1.4.9"},
                        "agentCapabilities": {"sessionCapabilities": {}},
                    }
                ),
            )
            with (
                patch.object(module, "AcpClient", return_value=old_client),
                patch.object(module.installer, "resolve_command", return_value=Path("agy")),
                self.assertRaisesRegex(AcpIncompatibleVersionError, "agy update"),
            ):
                await manager.ensure_started()
            self.assertFalse(manager.compatibility.compatible)

            # 2. Unsupported `acp` subcommand exit -> strict reject
            no_acp_client = types.SimpleNamespace(
                start=AsyncMock(),
                close=AsyncMock(),
                running=True,
                stderr_tail=['Error: unknown command "acp" for "agy"'],
                request=AsyncMock(side_effect=AcpProcessExited("exit 1")),
            )
            with (
                patch.object(module, "AcpClient", return_value=no_acp_client),
                patch.object(module.installer, "resolve_command", return_value=Path("agy")),
                self.assertRaisesRegex(AcpIncompatibleVersionError, "不支持 `acp`"),
            ):
                await manager.ensure_started()

            # 3. Missing resume/close -> degraded compatible (runs without calling resume/close)
            degraded_client = types.SimpleNamespace(
                start=AsyncMock(),
                close=AsyncMock(),
                running=True,
                stderr_tail=[],
                request=AsyncMock(
                    return_value={
                        "protocolVersion": 1,
                        "agentInfo": {"version": "1.5.10"},
                        "agentCapabilities": {"sessionCapabilities": {"load": {}}},
                    }
                ),
            )
            with (
                patch.object(module, "AcpClient", return_value=degraded_client),
                patch.object(module.installer, "resolve_command", return_value=Path("agy")),
            ):
                res_client = await manager.ensure_started()
                self.assertIs(res_client, degraded_client)
            self.assertTrue(manager.compatibility.compatible)
            self.assertTrue(manager.compatibility.degraded)
            self.assertFalse(manager.compatibility.supports_resume)
            self.assertFalse(manager.compatibility.supports_close)

    async def test_pending_deletes_flush_on_shutdown_when_locked_during_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = AntigravitySessionManager(root)
            manager.guard.workspace_root = root
            conv_dir = manager.app_data_root / "conversations"
            conv_dir.mkdir(parents=True)
            locked_db = conv_dir / "locked-sid.db"
            locked_db.write_text("locked", encoding="utf-8")

            with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                await manager._delete_acp_session("locked-sid")
            self.assertIn("locked-sid", manager._pending_delete_sids)
            self.assertTrue(locked_db.exists())

            await manager.shutdown()
            self.assertNotIn("locked-sid", manager._pending_delete_sids)
            self.assertFalse(locked_db.exists())

    async def test_concurrent_turns_on_same_session_key_do_not_close_active_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = AntigravitySessionManager(root)
            manager.guard.workspace_root = root
            manager.guard.enable_astrbot_mcp_bridge = False
            manager.default_thinking_effort = "low"

            first_prompt_entered = asyncio.Event()
            allow_first_prompt_finish = asyncio.Event()
            timeline: list[str] = []

            h1 = [
                {"role": "user", "content": "u1"},
                {"role": "assistant", "content": "a1"},
            ]
            manager.pool.put(
                SessionEntry(
                    "chat::c1",
                    "active-sid-1",
                    "c1",
                    "",
                    len(h1),
                    prompt_builder.history_head_hash(h1),
                    prompt_builder.history_tail_hash(h1),
                    turn_count=1,
                    model="gemini-3.8-flash",
                    thinking_level="low",
                )
            )

            async def req(method, params, **kwargs):
                if method == "session/close":
                    timeline.append(f"close:{params['sessionId']}")
                    return {}
                if method == "session/new":
                    timeline.append("new:sid-2")
                    return {"sessionId": "sid-2", **config("gemini-3.8-flash", "low")}
                sid = params["sessionId"]
                timeline.append(f"prompt_start:{sid}")
                if sid == "active-sid-1":
                    first_prompt_entered.set()
                    await allow_first_prompt_finish.wait()
                manager._on_notification(
                    "session/update",
                    {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"OK:{sid}"},
                        },
                    },
                )
                timeline.append(f"prompt_end:{sid}")
                return {"usage": {}, "stopReason": "end_turn"}

            manager._client = _fake_client(running=True, request=req)

            async def run_turn(contexts, prompt):
                return [
                    c
                    async for c in manager.stream_turn(
                        prompt=prompt,
                        session_id="chat",
                        conversation_id="c1",
                        contexts=contexts,
                        system_prompt="",
                        func_tool=None,
                        image_urls=None,
                        audio_urls=None,
                        model="gemini-3.8-flash",
                    )
                ]

            h2 = [*h1, {"role": "user", "content": "u2"}, {"role": "assistant", "content": "a2"}]
            t1 = asyncio.create_task(run_turn([*h2, {"role": "user", "content": "q1"}], "q1"))
            await first_prompt_entered.wait()
            # Overlapping request with reverted/same history must wait until t1 finishes before closing active-sid-1
            t2 = asyncio.create_task(run_turn([*h2, {"role": "user", "content": "q2"}], "q2"))
            await asyncio.sleep(0.02)
            self.assertNotIn("close:active-sid-1", timeline)
            allow_first_prompt_finish.set()
            r1, r2 = await asyncio.gather(t1, t2)
            self.assertEqual(r1[0]["text"], "OK:active-sid-1")
            self.assertEqual(r2[0]["text"], "OK:sid-2")
            self.assertLess(
                timeline.index("prompt_end:active-sid-1"),
                timeline.index("close:active-sid-1"),
            )

    async def test_failed_first_turn_discards_uncommitted_session_and_preserves_history(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = AntigravitySessionManager(root)
            manager.guard.workspace_root = root
            manager.guard.enable_astrbot_mcp_bridge = False
            manager.default_thinking_effort = "low"

            created: list[str] = []
            closed: list[str] = []
            prompts: list[str] = []
            attempt = 0

            async def req(method, params, **kwargs):
                nonlocal attempt
                if method == "session/new":
                    sid = f"sid-init-{len(created) + 1}"
                    created.append(sid)
                    return {"sessionId": sid, **config("gemini-3.8-flash", "high")}
                if method == "session/set_config_option":
                    attempt += 1
                    if attempt == 1:
                        raise AcpError(
                            "session/set_config_option", {"code": -32603, "message": "boom"}
                        )
                    return config("gemini-3.8-flash", params["value"])
                if method == "session/close":
                    closed.append(params["sessionId"])
                    return {}
                prompts.append(json.dumps(params["prompt"], ensure_ascii=False))
                manager._on_notification(
                    "session/update",
                    {
                        "sessionId": params["sessionId"],
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "RECOVERED"},
                        },
                    },
                )
                return {"usage": {}, "stopReason": "end_turn"}

            manager._client = _fake_client(running=True, request=req)
            contexts = [
                {"role": "user", "content": "PRIOR_HISTORY_MUST_SURVIVE"},
                {"role": "assistant", "content": "PRIOR_REPLY"},
                {"role": "user", "content": "CURRENT_Q"},
            ]

            with self.assertRaises(AcpError):
                _ = [
                    c
                    async for c in manager.stream_turn(
                        prompt="CURRENT_Q",
                        session_id="chat",
                        conversation_id="conv",
                        contexts=contexts,
                        system_prompt="SYS",
                        func_tool=None,
                        image_urls=None,
                        audio_urls=None,
                        model="gemini-3.8-flash",
                    )
                ]
            self.assertIsNone(manager.pool.get("chat::conv"))
            self.assertEqual(closed, ["sid-init-1"])

            out = [
                c
                async for c in manager.stream_turn(
                    prompt="CURRENT_Q",
                    session_id="chat",
                    conversation_id="conv",
                    contexts=contexts,
                    system_prompt="SYS",
                    func_tool=None,
                    image_urls=None,
                    audio_urls=None,
                    model="gemini-3.8-flash",
                )
            ]
            self.assertEqual(out[0]["text"], "RECOVERED")
            self.assertEqual(created, ["sid-init-1", "sid-init-2"])
            self.assertIn("PRIOR_HISTORY_MUST_SURVIVE", prompts[0])
            recovered = manager.pool.get("chat::conv")
            assert recovered is not None
            self.assertEqual(recovered.acp_session_id, "sid-init-2")

    async def test_unauthenticated_session_creation_fails_fast_without_auto_auth(self) -> None:
        """session/new returning code -32000 must fail fast without triggering authenticate."""
        manager = AntigravitySessionManager(self.data_root)
        manager.guard.workspace_root = self.data_root
        client = _fake_client(
            running=True,
            request=AsyncMock(
                side_effect=AcpError("session/new", {"code": -32000, "message": "auth required"})
            ),
        )
        manager._client = client
        with self.assertRaises(AcpAuthenticationRequiredError):
            await manager._create_acp_session_wrapper("chat", "conv", "", [])
        called_methods = [c.args[0] for c in client.request.call_args_list]
        self.assertEqual(called_methods, ["session/new"])
        self.assertNotIn("authenticate", called_methods)

    async def test_user_message_chunk_is_ignored_and_never_leaked_into_response(self) -> None:
        """Ensure user echo notifications (user_message_chunk) are filtered out of responses."""
        manager = AntigravitySessionManager(self.data_root)
        manager.guard.workspace_root = self.data_root
        manager.default_thinking_effort = "low"

        async def request(method, params, **kwargs):
            if method == "session/new":
                return {"sessionId": "sid-echo", **config()}
            self.assertEqual(method, "session/prompt")
            manager._on_notification(
                "session/update",
                {
                    "sessionId": "sid-echo",
                    "update": {
                        "sessionUpdate": "user_message_chunk",
                        "content": {
                            "type": "text",
                            "text": "用户提问<system_reminder>Current datetime: 2026-01-01</system_reminder>",
                        },
                    },
                },
            )
            manager._on_notification(
                "session/update",
                {
                    "sessionId": "sid-echo",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "我是真实的助手回答"},
                    },
                },
            )
            return {"usage": {}, "stopReason": "end_turn"}

        manager._client = _fake_client(running=True, request=request)
        chunks = [
            chunk
            async for chunk in manager.stream_turn(
                prompt="用户提问",
                session_id="chat",
                conversation_id="conv",
                contexts=[],
                system_prompt="",
                func_tool=None,
                image_urls=None,
                audio_urls=None,
                model="gemini-3.8-flash",
            )
        ]
        texts = [c["text"] for c in chunks if c.get("type") == "message"]
        self.assertEqual(texts, ["我是真实的助手回答"])
        for chunk in chunks:
            raw_text = str(chunk.get("text", ""))
            self.assertNotIn("system_reminder", raw_text)
            self.assertNotIn("用户提问", raw_text)

    async def test_usage_update_extracts_last_positive_context_token_usage(self) -> None:
        """Track the last positive usage_update.used value and ignore missing/zero resets."""
        raw_usage = {"inputTokens": 100}
        for used_values, expected in [([], None), ([0], None), ([0, 12461, 12958], 12958)]:
            with self.subTest(used_values=used_values):
                manager = AntigravitySessionManager(self.data_root)
                manager.guard.workspace_root = self.data_root
                manager.default_thinking_effort = "low"

                async def request(method, params, _values=used_values, **kwargs):
                    if method == "session/new":
                        return {"sessionId": "sid-usage", **config()}
                    for used in _values:
                        manager._on_notification(
                            "session/update",
                            {
                                "sessionId": "sid-usage",
                                "update": {
                                    "sessionUpdate": "usage_update",
                                    "used": used,
                                    "size": 1048576,
                                },
                            },
                        )
                    manager._on_notification(
                        "session/update",
                        {
                            "sessionId": "sid-usage",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": "DONE"},
                            },
                        },
                    )
                    return {"usage": raw_usage, "stopReason": "end_turn"}

                manager._client = _fake_client(running=True, request=request)
                chunks = [
                    chunk
                    async for chunk in manager.stream_turn(
                        prompt="hi",
                        session_id="chat",
                        conversation_id="conv",
                        contexts=[],
                        system_prompt="",
                        func_tool=None,
                        image_urls=None,
                        audio_urls=None,
                        model="gemini-3.8-flash",
                    )
                ]
                final = next(c for c in chunks if c.get("type") == "final")
                self.assertEqual(final["context_token_usage"], expected)
                self.assertEqual(final["usage"], raw_usage)

    async def test_provider_maps_token_usage_and_assigns_context_token_usage(self) -> None:
        """Verify provider fixes input_other/output arithmetic and assigns context_token_usage."""
        stubs = build_provider_stubs(api.logger)
        package = types.ModuleType("_acp_usage_test")
        package.__path__ = [str(Path(__file__).resolve().parents[1])]
        with patch.dict(sys.modules, stubs | {package.__name__: package}):
            prov_mod = importlib.import_module("_acp_usage_test.provider")
            runtime = prov_mod.get_runtime_manager()
            provider = prov_mod.AntigravityACPProvider(
                {"type": prov_mod.PROVIDER_TYPE_NAME, "model": "gemini-4-neon"}, {}
            )
            raw_usage = {
                "inputTokens": 19173,
                "outputTokens": 603,
                "cachedReadTokens": 31152,
                "cachedWriteTokens": 0,
                "thoughtTokens": 312,
                "totalTokens": 50928,
            }

            async def fake_stream(**kwargs):
                yield {"type": "message", "text": "OK"}
                yield {
                    "type": "final",
                    "usage": raw_usage,
                    "context_token_usage": 12958,
                    "stop_reason": "end_turn",
                }

            with patch.object(runtime, "stream_turn", side_effect=fake_stream):
                final_resp = [r async for r in provider.text_chat_stream(prompt="test")][-1]
            self.assertFalse(final_resp.is_chunk)
            self.assertEqual(final_resp.context_token_usage, 12958)
            assert final_resp.usage is not None
            self.assertEqual(
                (
                    final_resp.usage.input_other,
                    final_resp.usage.input_cached,
                    final_resp.usage.output,
                    final_resp.usage.total,
                ),
                (19173, 31152, 603, 50928),
            )
            for name in list(sys.modules):
                if name.startswith("_acp_usage_test."):
                    del sys.modules[name]

    async def test_tracked_context_tokens_across_compact_rebuild_and_astrbot_reset(self) -> None:
        """Accumulate positive AGY deltas across compacts/rebuilds; reset only on AstrBot reset."""
        manager = AntigravitySessionManager(self.data_root)
        manager.guard.workspace_root = self.data_root
        manager.guard.enable_astrbot_mcp_bridge = False
        manager.default_thinking_effort = "low"
        created = 0
        next_used = 0
        deny_next = False

        async def req(method, params, **kwargs):
            nonlocal created, deny_next
            if method == "session/new":
                created += 1
                return {"sessionId": f"sid-track-{created}", **config("gemini-3.8-flash", "low")}
            if method == "session/resume":
                raise AcpError("session/resume", {"code": -32002, "message": "not found"})
            if method == "session/close":
                return {}
            sid = params["sessionId"]
            if deny_next:
                deny_next = False
                manager._turn_denials[sid].append(
                    module.PermissionDenial(tool="run_command", reason="denied")
                )
                return {"usage": {}, "stopReason": "end_turn"}
            manager._on_notification(
                "session/update",
                {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "usage_update", "used": next_used, "size": 1048576},
                },
            )
            manager._on_notification(
                "session/update",
                {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "OK"},
                    },
                },
            )
            return {"usage": {}, "stopReason": "end_turn"}

        manager._client = _fake_client(running=True, request=req)

        async def turn(history: list[dict[str, Any]], prompt: str, used: int) -> int:
            nonlocal next_used
            next_used = used
            chunks = [
                c
                async for c in manager.stream_turn(
                    prompt=prompt,
                    session_id="chat",
                    conversation_id="conv",
                    contexts=[*history, {"role": "user", "content": prompt}],
                    system_prompt="",
                    func_tool=None,
                    image_urls=None,
                    audio_urls=None,
                    model="gemini-3.8-flash",
                )
            ]
            return next(c["context_token_usage"] for c in chunks if c.get("type") == "final")

        def append(hist: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
            return [
                *hist,
                {"role": "user", "content": f"u{n}"},
                {"role": "assistant", "content": f"a{n}"},
            ]

        h: list[dict[str, Any]] = []
        # 1. created -> 100k; 2. normal growth (+15k) -> 115k
        self.assertEqual(await turn(h, "p1", 100_000), 100_000)
        h = append(h, 1)
        self.assertEqual(await turn(h, "p2", 115_000), 115_000)
        # 3. AGY native auto-compact (delta=0) -> 115k; 4. post-compact (+4k) -> 119k
        h = append(h, 2)
        self.assertEqual(await turn(h, "p3", 20_000), 115_000)
        h = append(h, 3)
        self.assertEqual(await turn(h, "p4", 24_000), 119_000)
        # 5. resume failure rebuild -> inherits 119k despite used=21k
        manager.pool.clear()
        h = append(h, 4)
        self.assertEqual(await turn(h, "p5", 21_000), 119_000)
        # 6. permission-denied eviction -> non-reset rebuild inherits 119k; 7. growth (+5k) -> 124k
        h = append(h, 5)
        deny_next = True
        with self.assertRaises(module.AcpPermissionDeniedError):
            await turn(h, "p6_denied", 0)
        self.assertEqual(await turn(h, "p6_retry", 18_000), 119_000)
        h = append(h, 6)
        self.assertEqual(await turn(h, "p7", 23_000), 124_000)
        # 8. AstrBot llm_compress head replacement -> resets to 30k; 9. /clear -> resets to 1.5k
        h_compressed = [
            {"role": "user", "content": "Our previous history conversation summary: ..."},
            {"role": "assistant", "content": "Acknowledged."},
        ]
        self.assertEqual(await turn(h_compressed, "p8", 30_000), 30_000)
        self.assertEqual(await turn([], "fresh", 1_500), 1_500)


if __name__ == "__main__":
    unittest.main()
