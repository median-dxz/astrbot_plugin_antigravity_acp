from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import suppress

from typing import Any

from astrbot.api import AstrBotConfig, FunctionTool, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.provider.register import (
    provider_cls_map,
    provider_registry,
)

from .agy_acp.mcp_tool_bridge import should_expose_astrbot_tool
from .agy_acp.session_manager import get_runtime_manager
from .provider import (
    PROVIDER_TYPE_NAME,
    AntigravityACPProvider,
    unregister_antigravity_provider_adapter,
)


class _StarKVStoreAdapter:
    """Adapt AstrBot Star PluginKVStoreMixin methods to SessionKVStore."""

    def __init__(self, star: Star) -> None:
        self._star = star

    async def get(self, key: str, default: Any = None) -> Any:
        return await self._star.get_kv_data(key, default)

    async def put(self, key: str, value: Any) -> None:
        await self._star.put_kv_data(key, value)

    async def delete(self, key: str) -> None:
        await self._star.delete_kv_data(key)


class AntigravityACPPlugin(Star):
    """Lifecycle and command manager for the Google Antigravity ACP Provider."""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
    ) -> None:
        super().__init__(context)
        self.config = config
        self.runtime = get_runtime_manager()
        kv_store = _StarKVStoreAdapter(self) if hasattr(self, "get_kv_data") else None
        self.runtime.configure(
            config,
            star_context=context,
            data_root=StarTools.get_data_dir("astrbot_plugin_antigravity_acp"),
            kv_store=kv_store,
        )
        logger.info("Plugin loaded. Checking ACP daemon compatibility and login state asynchronously...")
        self.runtime.start_warmup()

    def _is_using_antigravity_provider(self, event: AstrMessageEvent) -> bool:
        prov = self.context.get_using_provider(event.unified_msg_origin)
        return prov is not None and prov.provider_config.get("type") == PROVIDER_TYPE_NAME

    @filter.on_llm_request()
    async def on_llm_request(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> None:
        """Strip duplicate AstrBot computer/web_search tools when routing to Antigravity ACP."""
        if not self._is_using_antigravity_provider(event):
            return
        if req.func_tool is None:
            return

        to_remove: list[str] = []
        for tool in list(req.func_tool.tools):
            if not isinstance(tool, FunctionTool):
                continue
            if not should_expose_astrbot_tool(
                tool,
                enable_agy_web_search=self.runtime.guard.enable_agy_web_search,
            ):
                to_remove.append(tool.name)

        for name in to_remove:
            req.func_tool.remove_tool(name)

    @filter.command_group("agy")
    def agy_group(self) -> None:
        """Antigravity ACP 管理指令组"""

    @filter.permission_type(filter.PermissionType.ADMIN)
    @agy_group.command("status")
    async def agy_status(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        """查看 Antigravity ACP 守护进程与沙盒状态"""
        st = self.runtime.status_summary()
        lines = [
            f"- 守护进程: {'运行中' if st.get('running') else '否 (惰性启动)'}",
            f"- ACP 版本: {st.get('version')}",
            f"- 协议兼容性: {st.get('compatibility_status')}（{st.get('compatibility_message')}）",
            f"- CLI 启动命令: {st.get('command')} {' '.join(st.get('args', []))}",
            f"- 插件专用 Profile: {st.get('profile')}",
            f"- 订阅层级: {st.get('tier')}",
            f"- 默认思考深度: {st.get('default_thinking_effort')}",
            f"- 活跃会话数: {st.get('active_sessions')}（已持久化: {st.get('persisted_sessions', 0)}）",
            f"- 本地 MCP 桥接端口: {st.get('mcp_port') or '未启动'}",
            f"- 终端命令沙盒: {st.get('shell_policy')}",
            f"- 文件访问沙盒: {st.get('file_policy')}",
            f"- 内置联网搜索: {'开启' if st.get('web_search') else '关闭'}",
        ]
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @agy_group.command("models")
    async def agy_models(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        """连接 ACP 并列出当前账号可用模型"""
        try:
            await self.runtime.ensure_started()
        except Exception as exc:
            yield event.plain_result(f"启动 Antigravity ACP 失败: {exc}")
            return

        lines = []

        select_models = [
            f"- {m.get('value')} ({m.get('name')})"
            for m in self.runtime.model_select_options
            if isinstance(m, dict)
        ]
        if select_models:
            lines.append("ACP 服务端模型:")
            lines.extend(select_models)

        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @agy_group.command("auth")
    async def agy_auth(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        """通过 ACP 协议检查当前登录与订阅状态"""
        try:
            result = await self.runtime.check_login()
        except Exception as exc:
            yield event.plain_result(f"检查认证状态失败：{exc}")
            return
        if result.authenticated:
            compat = self.runtime.compatibility
            compat_line = ""
            if not compat.compatible or compat.degraded:
                compat_line = f"\n- 兼容性提示: {compat.message}"
            display = (
                f"- 登录状态: 正常\n"
                f"- 订阅层级: {result.tier_name or '默认'}\n"
                f"- ACP 版本: {result.acp_version or '未知'}"
                f"{compat_line}"
            )
        elif result.error_code == -32000:
            display = "- 登录状态: 未登录\n请使用 /agy login 登录，无浏览器时请私聊发送 /agy login --no-browser。"
        else:
            prefix = f"ACP 错误 [{result.error_code}]: " if result.error_code is not None else ""
            compat_tip = (
                f"\n- 兼容性状态: {self.runtime.compatibility.message}"
                if not self.runtime.compatibility.compatible
                else ""
            )
            display = f"- 登录状态: 检查失败\n- 错误信息: {prefix}{result.error_message}{compat_tip}"
        yield event.plain_result(display)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @agy_group.command("login")
    async def agy_login(
        self, event: AstrMessageEvent, action: str = "", code: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        """使用官方 CLI 登录，支持 --no-browser、--code 和 --abort。"""
        runtime = self.runtime
        action = action.strip()
        if action == "--abort":
            if runtime.cancel_authentication():
                event.stop_event()
            else:
                yield event.plain_result("当前没有正在进行的认证请求。")
            return
        if action in ("--no-browser", "--code") and not event.is_private_chat():
            yield event.plain_result("请在管理员私聊中进行无浏览器登录，切勿在群内发送授权码。")
            return
        if action == "--code":
            if not code or any(c.isspace() for c in code):
                yield event.plain_result("请使用 /agy login --code <授权码>")
                return
            if runtime.login_origin != event.unified_msg_origin:
                yield event.plain_result("请在发起无浏览器登录的原私聊中提交授权码。")
                return
            try:
                await runtime.submit_login_code(code)
            except (RuntimeError, OSError) as exc:
                yield event.plain_result(str(exc))
            else:
                event.stop_event()
            return
        if action not in ("", "--no-browser") or code:
            yield event.plain_result("用法：/agy login [--no-browser | --code <授权码> | --abort]")
            return
        if runtime._current_auth_task is not None:
            yield event.plain_result("当前已有登录请求。如需取消，请发送 /agy login --abort")
            return

        no_browser = action == "--no-browser"
        runtime.login_origin = event.unified_msg_origin if no_browser else None
        login_url = asyncio.get_running_loop().create_future()
        if no_browser:
            runtime.code_submitted = asyncio.get_running_loop().create_future()
        auth_task = asyncio.create_task(runtime.authenticate(login_url, no_browser=no_browser))
        runtime._current_auth_task = auth_task
        try:
            await asyncio.wait([auth_task, login_url], return_when=asyncio.FIRST_COMPLETED)
            if not auth_task.done():
                if no_browser:
                    tip = f"请打开链接授权，再在此私聊发送 /agy login --code <授权码>\n{login_url.result()}"
                else:
                    tip = "请在运行 AstrBot 的电脑上完成浏览器授权。"
                    if event.is_private_chat():
                        tip += f"若未自动打开，请在该电脑访问以下链接。\n{login_url.result()}"
                yield event.plain_result(
                    f"{tip}\n登录等待 5 分钟，取消请发送 /agy login --abort"
                )
            if runtime.code_submitted is not None:
                await asyncio.wait(
                    [auth_task, runtime.code_submitted], return_when=asyncio.FIRST_COMPLETED
                )
                if runtime.code_submitted.done():
                    yield event.plain_result("授权码已提交，正在验证登录状态。")
            await auth_task
            yield event.plain_result("已完成 Antigravity 登录，ACP 验证通过。")
        except asyncio.CancelledError:
            if not auth_task.cancelled():
                raise
            yield event.plain_result("登录认证已取消。")
        except TimeoutError:
            yield event.plain_result("登录认证超时。")
        except (OSError, RuntimeError) as exc:
            yield event.plain_result(f"登录认证失败：{exc}")
        finally:
            if not auth_task.done():
                auth_task.cancel()
                with suppress(asyncio.CancelledError):
                    await auth_task
            runtime._current_auth_task = None
            runtime.login_origin = None
            runtime.code_submitted = None

    async def terminate(self) -> None:
        """Cleanly shut down ACP daemon and HTTP MCP server on plugin unload/reload."""

        # temporary: remove provider from registry
        meta = provider_cls_map.get(PROVIDER_TYPE_NAME)
        if meta is not None and meta.cls_type is AntigravityACPProvider:
            provider_cls_map.pop(PROVIDER_TYPE_NAME, None)
            provider_registry[:] = [item for item in provider_registry if item is not meta]

        await self.runtime.shutdown()
        unregister_antigravity_provider_adapter()
