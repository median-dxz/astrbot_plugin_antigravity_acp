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
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _NoopLogger:
    def _noop(self, *args: object, **kwargs: object) -> None:
        pass

    debug = info = warning = error = exception = _noop


api = types.ModuleType("astrbot.api")
api.logger = _NoopLogger()
sys.modules["astrbot"] = types.ModuleType("astrbot")
sys.modules["astrbot.api"] = api

from agy_acp import session_manager as module  # noqa: E402
from agy_acp.acp_client import AcpClient, AcpError  # noqa: E402
from agy_acp.session_manager import (  # noqa: E402
    AcpAuthenticationRequiredError,
    AntigravitySessionManager,
)
from agy_acp.session_pool import SessionEntry, SessionPool  # noqa: E402


def config(model: str = "gemini-3.8-flash", thinking: str = "low") -> dict:
    return {
        "configOptions": [
            {"id": "model", "currentValue": model},
            {"id": "thinking_level", "currentValue": thinking},
        ]
    }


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
                manager.pool.acquire_session = AsyncMock(return_value=(entry(), "created"))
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
                args = manager._apply_model_and_thinking.await_args.args
                self.assertEqual(args[2:], ("chosen-model", expected))

    async def test_login_check_uses_native_acp_rpc_and_detects_unauthenticated_state(self) -> None:
        manager = AntigravitySessionManager(self.data_root)
        manager.tier_info = {}
        client = types.SimpleNamespace(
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

        class ProviderBase:
            def __init__(self, provider_config, provider_settings):
                self.provider_config = provider_config

            def set_model(self, model):
                self.model = model

            def get_model(self):
                return self.model

            def _ensure_message_to_dicts(self, contexts):
                return contexts or []

        class StarBase:
            def __init__(self, context):
                self.context = context

        class Response(types.SimpleNamespace):
            def __init__(self, **kwargs):
                super().__init__(
                    **(
                        {
                            "is_chunk": False,
                            "completion_text": "",
                            "reasoning_content": None,
                            "usage": None,
                        }
                        | kwargs
                    )
                )

        def identity(*args, **kwargs):
            return lambda value: value

        def command_group(*args, **kwargs):
            def decorate(fn):
                fn.command = identity
                return fn

            return decorate

        star_tools = types.SimpleNamespace(
            get_data_dir=staticmethod(
                lambda plugin_name="astrbot_plugin_antigravity_acp": self.data_root
            )
        )
        stubs = {}
        for name, attrs in {
            "astrbot.api": {
                "logger": api.logger,
                "AstrBotConfig": dict,
                "FunctionTool": object,
                "ToolSet": object,
            },
            "astrbot.api.star": {
                "Star": StarBase,
                "Context": object,
                "StarTools": star_tools,
            },
            "astrbot.api.event": {
                "AstrMessageEvent": object,
                "MessageEventResult": object,
                "filter": types.SimpleNamespace(
                    on_llm_request=identity,
                    command_group=command_group,
                    permission_type=identity,
                    PermissionType=types.SimpleNamespace(ADMIN="admin"),
                ),
            },
            "astrbot.api.provider": {
                "ProviderRequest": object,
                "LLMResponse": Response,
                "Provider": ProviderBase,
                "ProviderType": types.SimpleNamespace(CHAT_COMPLETION="chat_completion"),
            },
            "astrbot.core.agent.message": {"ContentPart": object, "Message": object},
            "astrbot.core.platform.astr_message_event": {
                "current_message_event": types.SimpleNamespace(get=lambda: None)
            },
            "astrbot.core.provider.entities": {
                "TokenUsage": object,
                "ToolCallsResult": object,
            },
            "astrbot.core.provider.register": {
                "provider_cls_map": {},
                "provider_registry": [],
                "register_provider_adapter": identity,
            },
        }.items():
            stub = types.ModuleType(name)
            stub.__dict__.update(attrs)
            stubs[name] = stub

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
            dispatcher_client = AcpClient(lambda *_: None, lambda *_: None, lambda _: None)
            sent = []

            async def send(msg):
                sent.append(msg)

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
            types.SimpleNamespace(request=request), session, "gemini-3.8-flash", "low"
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
            types.SimpleNamespace(request=request), session, "gemini-4-argon", "low"
        )
        self.assertEqual(calls, ["model", "thinking_level"])
        self.assertEqual(session.thinking_level, "low")

    async def test_ignored_thinking_value_is_not_cached_as_success(self) -> None:
        manager = AntigravitySessionManager(self.data_root)
        client = types.SimpleNamespace(request=AsyncMock(return_value=config(thinking="high")))
        session = entry()
        with self.assertRaises(RuntimeError):
            await manager._apply_model_and_thinking(client, session, "gemini-3.8-flash", "low")
        self.assertEqual(session.thinking_level, "high")

    async def test_config_rpc_errors_propagate(self) -> None:
        manager = AntigravitySessionManager(self.data_root)
        client = types.SimpleNamespace(
            request=AsyncMock(
                side_effect=AcpError(
                    "session/set_config_option", {"code": -32602, "message": "unsupported"}
                )
            )
        )
        with self.assertRaises(AcpError):
            await manager._apply_model_and_thinking(client, entry(), "gemini-3.8-flash", "low")

    async def test_new_session_reads_actual_config_and_warmup_does_not_switch_models(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = AntigravitySessionManager(Path(directory))
            manager.guard.workspace_root = Path(directory)
            manager.guard.enable_astrbot_mcp_bridge = False
            manager.default_thinking_effort = "low"
            client = types.SimpleNamespace(
                running=True, request=AsyncMock(return_value={"sessionId": "sid-1", **config()})
            )
            manager._client = client
            session = await manager._create_acp_session_wrapper(
                "__prewarmed_idle_test", None, "", []
            )
            self.assertEqual((session.model, session.thinking_level), ("gemini-3.8-flash", "low"))
            self.assertEqual([c.args[0] for c in client.request.call_args_list], ["session/new"])

    async def test_cli_initial_config_is_recorded_without_claiming_requested_thinking(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = AntigravitySessionManager(Path(directory))
            manager.guard.workspace_root = Path(directory)
            manager.guard.enable_astrbot_mcp_bridge = False
            manager.default_thinking_effort = "low"
            manager._client = types.SimpleNamespace(
                running=True,
                request=AsyncMock(return_value={"sessionId": "sid-1", **config(thinking="high")}),
            )
            session = await manager._create_acp_session_wrapper(
                "__prewarmed_idle_test", None, "", []
            )
            self.assertEqual(session.thinking_level, "high")

    async def test_warm_mcp_keys_are_unique_after_refill(self) -> None:
        pool = SessionPool(warm_target_size=2)
        keys = []

        async def create(**params):
            keys.append(params["session_key"])
            session = entry(thinking="low")
            session.acp_session_id = f"sid-{len(keys)}"
            session.mcp_session_key = params["session_key"]
            return session

        await pool.refill_pool(create)
        await pool.acquire_session("chat", "conv", "", [], is_ephemeral=False, create_fn=create)
        await pool.refill_pool(create)
        await pool.stop_refill()
        self.assertEqual(len(keys), len(set(keys)))

    async def test_history_and_persona_are_injected_once_for_both_created_and_warm_sessions(
        self,
    ) -> None:
        for warm in (False, True):
            with self.subTest(warm=warm), tempfile.TemporaryDirectory() as directory:
                manager = AntigravitySessionManager(Path(directory))
                manager.guard.workspace_root = Path(directory)
                manager.default_thinking_effort = "low"
                manager.pool.warm_target_size = 0
                sent = []

                async def request(method, params, **kwargs):
                    sent.append((method, params))
                    if method == "session/new":
                        return {"sessionId": "sid-1", **config()}
                    self.assertEqual(method, "session/prompt")
                    manager._on_notification(
                        "session/update",
                        {
                            "sessionId": "sid-1",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": "PONG"},
                            },
                        },
                    )
                    return {"usage": {}, "stopReason": "end_turn"}

                manager._client = types.SimpleNamespace(running=True, request=request)
                if warm:
                    session = entry(thinking="low")
                    session.mcp_session_key = "__prewarmed_idle_test"
                    manager.pool._warm_pool.append(session)
                history = [
                    {"role": "user" if i % 2 == 0 else "assistant", "content": f"HISTORY_MARK_{i}"}
                    for i in range(6)
                ]
                output = [
                    chunk
                    async for chunk in manager.stream_turn(
                        prompt="new message",
                        session_id="chat",
                        conversation_id="conv",
                        contexts=history,
                        system_prompt="PERSONA_MARK",
                        func_tool=None,
                        image_urls=None,
                        audio_urls=None,
                        model="gemini-3.8-flash",
                    )
                ]
                self.assertEqual(output[0]["text"], "PONG")
                payload = json.dumps(sent)
                for marker in ["PERSONA_MARK", *[f"HISTORY_MARK_{i}" for i in range(6)]]:
                    self.assertEqual(payload.count(marker), 1, marker)
                if warm:
                    manager.mcp_bridge.bind_turn("another-chat", None)
                    routed = manager.mcp_bridge._resolve_ctx(
                        types.SimpleNamespace(query={"sid": "__prewarmed_idle_test"}), {}
                    )
                    self.assertEqual(routed.session_key, "chat::conv")

    async def test_warm_session_thinking_is_updated_after_acquisition(self) -> None:
        pool = SessionPool(warm_target_size=0)
        warm = entry(thinking="high")
        pool._warm_pool.append(warm)
        create = AsyncMock(return_value=entry(thinking="low"))
        acquired, source = await pool.acquire_session(
            "chat", "conv", "", [], is_ephemeral=False, create_fn=create
        )
        self.assertEqual(source, "prewarmed")
        self.assertIs(acquired, warm)
        create.assert_not_awaited()

        client = types.SimpleNamespace(request=AsyncMock(return_value=config(thinking="low")))
        manager = AntigravitySessionManager(self.data_root)
        await manager._apply_model_and_thinking(client, acquired, "gemini-3.8-flash", "low")
        client.request.assert_awaited_once()
        self.assertEqual(client.request.await_args.args[1]["configId"], "thinking_level")
        self.assertEqual(client.request.await_args.args[1]["value"], "low")
        self.assertEqual(acquired.thinking_level, "low")

    async def test_unauthenticated_session_creation_fails_fast_without_auto_auth(self) -> None:
        """session/new returning code -32000 must fail fast without triggering authenticate."""
        manager = AntigravitySessionManager(self.data_root)
        manager.guard.workspace_root = self.data_root
        client = types.SimpleNamespace(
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
        manager.pool.warm_target_size = 0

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

        manager._client = types.SimpleNamespace(running=True, request=request)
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


if __name__ == "__main__":
    unittest.main()
