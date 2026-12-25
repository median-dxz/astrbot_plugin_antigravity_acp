"""Unit tests for authentication state detection, login command interaction, and warmup behavior."""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import types
import unittest
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

_plugin_root = Path(__file__).resolve().parents[1]
if str(_plugin_root) not in sys.path:
    sys.path.insert(0, str(_plugin_root))


class _NoopLogger:
    def _noop(self, *args: object, **kwargs: object) -> None:
        pass

    debug = info = warning = error = exception = _noop


api = types.ModuleType("astrbot.api")
setattr(api, "logger", _NoopLogger())  # noqa: B010
sys.modules["astrbot"] = types.ModuleType("astrbot")
sys.modules["astrbot.api"] = api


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
        self._kv: dict[str, object] = {}

    async def get_kv_data(self, key, default=None):
        return self._kv.get(key, default)

    async def put_kv_data(self, key, value):
        self._kv[key] = value

    async def delete_kv_data(self, key):
        self._kv.pop(key, None)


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


_star_tools = types.SimpleNamespace(
    get_data_dir=staticmethod(
        lambda plugin_name="astrbot_plugin_antigravity_acp": (
            Path(tempfile.gettempdir()) / plugin_name
        )
    )
)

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
        "StarTools": _star_tools,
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
    sys.modules[name] = stub

pkg_name = "astrbot_plugin_antigravity_acp"
if pkg_name not in sys.modules:
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(_plugin_root)]
    sys.modules[pkg_name] = pkg

main_mod = importlib.import_module(f"{pkg_name}.main")
session_manager_mod = importlib.import_module(f"{pkg_name}.agy_acp.session_manager")
acp_client_mod = importlib.import_module(f"{pkg_name}.agy_acp.acp_client")

AcpError = acp_client_mod.AcpError
AntigravitySessionManager = session_manager_mod.AntigravitySessionManager
AcpAuthenticationRequiredError = session_manager_mod.AcpAuthenticationRequiredError
CompatibilityStatus = session_manager_mod.CompatibilityStatus
AntigravityACPPlugin = main_mod.AntigravityACPPlugin


class AuthFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_root = Path(self.tmp.name)
        self.manager = AntigravitySessionManager(data_root=self.data_root)
        self.manager.guard.workspace_root = self.data_root

    async def asyncTearDown(self) -> None:
        if self.manager._client and hasattr(self.manager._client, "close"):
            await self.manager.shutdown()
        self.tmp.cleanup()

    async def test_session_new_fails_fast_when_unauthenticated(self) -> None:
        """session/new returning code -32000 raises AcpAuthenticationRequiredError without retry."""
        client = types.SimpleNamespace(
            running=True,
            request=AsyncMock(
                side_effect=AcpError("session/new", {"code": -32000, "message": "Sign in required"})
            ),
        )
        self.manager._client = client

        with self.assertRaises(AcpAuthenticationRequiredError) as ctx:
            await self.manager._create_acp_session_wrapper("chat", "conv", "", [])

        self.assertIn("not authenticated", str(ctx.exception))
        self.assertIn("/agy login", str(ctx.exception))
        self.assertEqual(client.request.await_count, 1)
        self.assertEqual(client.request.call_args_list[0].args[0], "session/new")

    async def test_cancel_authentication_aborts_in_flight_task(self) -> None:
        """cancel_authentication cleanly cancels an active auth task."""
        self.assertFalse(self.manager.cancel_authentication())

        async def mock_long_auth() -> None:
            await asyncio.sleep(100)

        task = asyncio.create_task(mock_long_auth())
        self.manager._current_auth_task = task
        self.assertTrue(self.manager.cancel_authentication())
        self.assertTrue(task.cancelling() or task.cancelled())
        with suppress(asyncio.CancelledError):
            await task

    async def test_agy_login_command_yields_auth_url_and_supports_abort(self) -> None:
        """agy_login yields the OAuth URL promptly and supports cancelling via --abort."""
        plugin = AntigravityACPPlugin.__new__(AntigravityACPPlugin)
        plugin.context = None
        plugin.runtime = self.manager

        event = types.SimpleNamespace(plain_result=str, is_private_chat=lambda: True, stop_event=Mock())
        results = [r async for r in plugin.agy_login(event, action="--abort")]
        self.assertEqual(len(results), 1)
        self.assertIsNone(self.manager._current_auth_task)

        probe_url = "https://accounts.google.com/prompt-probe"
        auth_future = asyncio.Future()

        async def fake_authenticate(login_url, *, no_browser: bool) -> None:
            self.assertFalse(no_browser)
            login_url.set_result(probe_url)
            await auth_future

        self.manager.authenticate = fake_authenticate

        login_gen = plugin.agy_login(event, action="")
        first_msg = await login_gen.__anext__()
        self.assertIn(probe_url, first_msg)
        self.assertIn("/agy login --abort", first_msg)

        auth_task = self.manager._current_auth_task
        abort_results = [r async for r in plugin.agy_login(event, action="--abort")]
        self.assertEqual(abort_results, [])
        self.assertTrue(auth_task.cancelling() or auth_task.cancelled())

        await login_gen.__anext__()
        with self.assertRaises(StopAsyncIteration):
            await login_gen.__anext__()
        self.assertIsNone(self.manager._current_auth_task)

    async def test_headless_login_accepts_code_only_once_from_original_private_chat(self) -> None:
        plugin = AntigravityACPPlugin.__new__(AntigravityACPPlugin)
        plugin.runtime = self.manager
        event = types.SimpleNamespace(
            plain_result=str, is_private_chat=lambda: True, unified_msg_origin="private:admin", stop_event=Mock()
        )
        stdout = asyncio.StreamReader()
        stdout.feed_data(b"  https://accounts.google.com/o/oauth2/auth?test\n")
        stdin = Mock(drain=AsyncMock())
        stdin.close.side_effect = stdout.feed_eof
        proc = Mock(stdout=stdout, stdin=stdin, wait=AsyncMock(return_value=0), returncode=0)
        self.manager.check_login = AsyncMock(return_value=types.SimpleNamespace(authenticated=True))
        with (
            patch.object(session_manager_mod.installer, "resolve_command", return_value="agy"),
            patch.object(asyncio, "create_subprocess_exec", return_value=proc),
        ):
            login = plugin.agy_login(event, "--no-browser")
            await anext(login)
            event.unified_msg_origin = "private:other"
            await anext(plugin.agy_login(event, "--code", "wrong"))
            stdin.write.assert_not_called()
            event.unified_msg_origin = "private:admin"
            self.assertEqual([r async for r in plugin.agy_login(event, "--code", "example")], [])
            await anext(plugin.agy_login(event, "--code", "duplicate"))
            stdin.write.assert_called_once_with(b"example\n")
            async for _ in login:
                pass

    async def test_warmup_skips_cleanly_when_unauthenticated(self) -> None:
        """warmup_ephemeral catches AcpAuthenticationRequiredError and exits quietly."""
        self.manager.ensure_started = AsyncMock()
        self.manager.check_login = AsyncMock(
            side_effect=AcpAuthenticationRequiredError("auth required")
        )

        await self.manager.warmup_ephemeral()
        self.manager.ensure_started.assert_awaited_once()
        self.manager.check_login.assert_awaited_once()

    async def test_reload_checks_login_without_using_cached_tier(self) -> None:
        self.manager.tier_info = {"name": "stale"}
        self.manager.configure({})
        client = types.SimpleNamespace(
            running=True,
            request=AsyncMock(
                return_value={"_meta": {"antigravity": {"tier": {"name": "current"}}}}
            ),
        )
        self.manager._client = client
        self.manager.authenticate = AsyncMock()

        await self.manager.warmup_ephemeral()

        client.request.assert_awaited_once()
        self.assertEqual(client.request.await_args.args[0], "session/new")
        self.assertEqual(self.manager.tier_info["name"], "current")
        self.manager.authenticate.assert_not_awaited()

    async def test_check_login_detects_unauthenticated_via_native_acp(self) -> None:
        """check_login probes via native ACP session/new and reports unauthenticated on -32000."""
        self.manager.tier_info = {}
        client = types.SimpleNamespace(
            running=True,
            request=AsyncMock(
                side_effect=AcpError("session/new", {"code": -32000, "message": "Sign in required"})
            ),
        )
        self.manager._client = client
        self.manager.last_auth_url = "https://accounts.google.com/test-probe"

        result = await self.manager.check_login()
        self.assertFalse(result.authenticated)
        self.assertEqual(result.error_code, -32000)
        self.assertEqual(result.auth_url, "https://accounts.google.com/test-probe")

    async def test_check_login_reports_tier_when_authenticated(self) -> None:
        """check_login returns tier_info and model_select_options when already populated."""
        self.manager.tier_info = {"name": "Google AI Ultra", "description": "Active subscription"}
        self.manager.model_select_options = [{"value": "gemini-4-hydrogen"}]
        self.manager._client = types.SimpleNamespace(running=True, request=AsyncMock())
        result = await self.manager.check_login()
        self.assertTrue(result.authenticated)
        self.assertEqual(result.tier_name, "Google AI Ultra")
        self.assertIsNone(result.error_code)

    async def test_star_kv_adapter_and_commands_display_compatibility(self) -> None:
        """AntigravityACPPlugin binds Star KV storage and surfaces compatibility in /agy status|auth."""
        plugin = AntigravityACPPlugin.__new__(AntigravityACPPlugin)
        StarBase.__init__(plugin, context=None)
        plugin.runtime = self.manager
        adapter = main_mod._StarKVStoreAdapter(plugin)
        await adapter.put("k", {"v": 1})
        self.assertEqual(await adapter.get("k"), {"v": 1})
        await adapter.delete("k")
        self.assertIsNone(await adapter.get("k"))

        self.manager.compatibility = CompatibilityStatus(
            compatible=True,
            degraded=True,
            acp_version="1.5.10",
            supports_resume=False,
            supports_close=False,
            message="已降级，建议执行 agy update",
        )
        self.manager.check_login = AsyncMock(
            return_value=session_manager_mod.LoginCheckResult(
                authenticated=True, tier_name="Pro", acp_version="1.5.10"
            )
        )
        event = types.SimpleNamespace(plain_result=lambda text: text)
        status_out = await anext(plugin.agy_status(event))
        auth_out = await anext(plugin.agy_auth(event))
        self.assertIn("降级兼容", status_out)
        self.assertIn("agy update", status_out)
        self.assertIn("兼容性提示", auth_out)
        self.assertIn("agy update", auth_out)


if __name__ == "__main__":
    unittest.main()
