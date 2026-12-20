"""In-process localhost HTTP MCP bridge exposing AstrBot FunctionTools to agy_acp_server."""

from __future__ import annotations

import copy
import importlib
import inspect
import json
import time
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from aiohttp import web
from astrbot.api import logger

PERF_CONTEXT = web.RequestKey("acp_perf_context", dict)

_COMPUTER_TOOL_MODULES = (
    "astrbot.core.astr_agent_runtime.tools.computer_tools",
    "astrbot.core.tools.computer_tools",
)
_computer_tool_classes_cache: tuple[type, ...] | None = None

SUBAGENT_TOOL_ORIGIN = "astrbot.core.astr_agent_runtime.main_agent.subagent"
WEB_SEARCH_TOOL_NAMES = frozenset(
    {
        "web_search_baidu",
        "web_search_tavily",
        "web_search_bocha",
        "web_search_brave",
        "web_search_firecrawl",
        "web_search_exa",
        "web_search_anysearch",
        "web_search_deepseek",
        "web_search_serpapi",
        "news_search_serpapi",
        "image_search_serpapi",
        "finance_search_serpapi",
        "scholar_search_serpapi",
    }
)


def _get_astrbot_computer_tool_classes() -> tuple[type, ...]:
    """Load AstrBot computer tool classes; fail closed if AstrBot core exists but module paths moved."""
    global _computer_tool_classes_cache
    if _computer_tool_classes_cache is not None:
        return _computer_tool_classes_cache

    try:
        from astrbot.core.agent.tool import FunctionTool
    except ImportError:
        return ()

    mod = None
    for module_name in _COMPUTER_TOOL_MODULES:
        try:
            mod = importlib.import_module(module_name)
            break
        except ImportError:
            continue

    if mod is None:
        raise RuntimeError(
            "Unable to import AstrBot computer_tools for MCP bridge filtering; "
            "refusing to expose tools without computer-tool isolation."
        )

    classes = tuple(
        obj
        for name in getattr(mod, "__all__", ())
        if isinstance((obj := getattr(mod, name, None)), type) and issubclass(obj, FunctionTool)
    )
    if not classes:
        raise RuntimeError(
            f"No FunctionTool subclasses found in {mod.__name__}; "
            "refusing to expose tools without computer-tool isolation."
        )

    _computer_tool_classes_cache = classes
    return classes


def _resolve_astrbot_tool_runtime() -> tuple[Any, Any, Any]:
    """Import AstrBot tool executor and agent context across 4.30+ and 4.29.x."""
    try:
        from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
    except ImportError:
        from astrbot.core.astr_agent_tool_exec import (  # type: ignore[import-not-found]
            FunctionToolExecutor,
        )
    try:
        from astrbot.api.agents import AgentContextWrapper, AstrAgentContext
    except ImportError:
        from astrbot.core.astr_agent_context import (  # type: ignore[import-not-found]
            AgentContextWrapper,
            AstrAgentContext,
        )
    return AgentContextWrapper, AstrAgentContext, FunctionToolExecutor


def should_expose_astrbot_tool(tool: Any, *, enable_agy_web_search: bool = True) -> bool:
    """Return True if an AstrBot FunctionTool should be exposed to Antigravity ACP."""
    if not getattr(tool, "active", True):
        return False
    # Security boundary: block AstrBot computer/sandbox tools so plugin file/shell policy cannot be bypassed.
    computer_tool_classes = _get_astrbot_computer_tool_classes()
    if computer_tool_classes and isinstance(tool, computer_tool_classes):
        return False
    # Runtime boundary: AstrBot 4.30+ native subagent tools require private `_runtime` unavailable to Providers.
    if getattr(tool, "handler_module_path", None) == SUBAGENT_TOOL_ORIGIN:
        return False
    # Deduplication: suppress duplicate search tools while keeping URL extraction tools.
    return not (enable_agy_web_search and getattr(tool, "name", "") in WEB_SEARCH_TOOL_NAMES)


@dataclass
class TurnToolContext:
    session_key: str
    tools: dict[str, Any]
    event: Any = None
    star_context: Any = None
    acp_session_id: str | None = None


class LocalHttpMcpBridge:
    """Single in-process HTTP MCP endpoint (`http://127.0.0.1:<port>/mcp?sid=<session_key>`)."""

    def __init__(self) -> None:
        self._runner: web.AppRunner | None = None
        self._port: int = 0
        self._by_session_key: dict[str, TurnToolContext] = {}
        self._by_acp_session: dict[str, TurnToolContext] = {}
        self._latest_ctx: TurnToolContext | None = None

    @property
    def port(self) -> int:
        return self._port

    async def start(self) -> int:
        if self._runner is not None and self._port > 0:
            return self._port

        @web.middleware
        async def trace_request(request: web.Request, handler: Any) -> web.StreamResponse:
            started = time.perf_counter()
            status: int | str = "error"
            try:
                response = await handler(request)
                status = response.status
                return response
            finally:
                perf = request.get(PERF_CONTEXT, {})
                logger.debug(
                    "[ACP] mcp_end method=%s rpc=%s sid=%s status=%s elapsed_ms=%.1f",
                    perf.get("method", request.method),
                    perf.get("rpc", "-"),
                    perf.get("sid", "-"),
                    status,
                    (time.perf_counter() - started) * 1000,
                )

        app = web.Application(middlewares=[trace_request])
        app.router.add_route("*", "/mcp", self._handle_http)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self._port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        logger.info("LocalHttpMcpBridge listening on http://127.0.0.1:%d/mcp", self._port)
        return self._port

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._port = 0
        self._by_session_key.clear()
        self._by_acp_session.clear()
        self._latest_ctx = None

    def url_for(self, session_key: str) -> str:
        return f"http://127.0.0.1:{self._port}/mcp?sid={quote(session_key, safe='')}"

    def bind_turn(
        self,
        session_key: str,
        tool_set: Any,
        *,
        event: Any = None,
        star_context: Any = None,
        enable_agy_web_search: bool = True,
        acp_session_id: str | None = None,
    ) -> TurnToolContext:
        tools_map: dict[str, Any] = {}
        raw_tools = getattr(tool_set, "tools", None) or []
        for tool in raw_tools:
            if should_expose_astrbot_tool(tool, enable_agy_web_search=enable_agy_web_search):
                tools_map[tool.name] = tool

        existing = self._by_session_key.get(session_key)
        resolved_acp_sid = acp_session_id or (existing.acp_session_id if existing else None)
        ctx = TurnToolContext(
            session_key=session_key,
            tools=tools_map,
            event=event,
            star_context=star_context,
            acp_session_id=resolved_acp_sid,
        )
        self._by_session_key[session_key] = ctx
        if resolved_acp_sid:
            self._by_acp_session[resolved_acp_sid] = ctx
        self._latest_ctx = ctx
        return ctx

    def bind_acp_session(self, session_key: str, acp_session_id: str) -> None:
        ctx = self._by_session_key.get(session_key)
        if ctx is not None:
            ctx.acp_session_id = acp_session_id
            self._by_acp_session[acp_session_id] = ctx

    def _resolve_ctx(self, request: web.Request, params: dict[str, Any]) -> TurnToolContext | None:
        sid = request.query.get("sid")
        if sid and sid in self._by_session_key:
            return self._by_session_key[sid]
        raw_meta = params.get("_meta")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        acp_sid = meta.get("antigravity.google/conversation_id")
        if isinstance(acp_sid, str) and acp_sid in self._by_acp_session:
            return self._by_acp_session[acp_sid]
        return self._latest_ctx

    async def _handle_http(self, request: web.Request) -> web.StreamResponse:
        if request.method != "POST":
            return web.Response(status=405)
        try:
            msg = await request.json()
        except (ValueError, UnicodeDecodeError):
            return web.Response(status=400)

        method = msg.get("method")
        params: dict[str, Any] = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        ctx = self._resolve_ctx(request, params)
        perf = {
            "method": method,
            "rpc": msg.get("id", "-"),
            "sid": ctx.acp_session_id if ctx is not None else "-",
        }
        request[PERF_CONTEXT] = perf
        logger.debug(
            "[ACP] mcp_start method=%s rpc=%s sid=%s tools=%d",
            method,
            perf["rpc"],
            perf["sid"],
            len(ctx.tools) if ctx is not None else 0,
        )
        if "id" not in msg:
            return web.Response(status=202)

        msg_id = msg["id"]
        if method == "initialize":
            proto_ver = params.get("protocolVersion") or "2025-11-25"
            result: dict[str, Any] = {
                "protocolVersion": proto_ver,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "astrbot_tools", "version": "0.2.0"},
            }
            return web.json_response({"jsonrpc": "2.0", "id": msg_id, "result": result})

        if method == "ping":
            return web.json_response({"jsonrpc": "2.0", "id": msg_id, "result": {}})

        if method == "tools/list":
            ctx = self._resolve_ctx(request, params)
            tools_payload = []
            if ctx is not None:
                for tool in ctx.tools.values():
                    schema = copy.deepcopy(getattr(tool, "parameters", None)) or {
                        "type": "object",
                        "properties": {},
                    }
                    if "type" not in schema:
                        schema["type"] = "object"
                    if "properties" not in schema:
                        schema["properties"] = {}
                    tools_payload.append(
                        {
                            "name": tool.name,
                            "description": getattr(tool, "description", "") or tool.name,
                            "inputSchema": schema,
                        }
                    )
            return web.json_response(
                {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tools_payload}}
            )

        if method == "tools/call":
            ctx = self._resolve_ctx(request, params)
            tool_name = str(params.get("name") or "")
            raw_args = params.get("arguments")
            tool_args = raw_args if isinstance(raw_args, dict) else {}
            result = await self._execute_tool(ctx, tool_name, tool_args)
            return web.json_response({"jsonrpc": "2.0", "id": msg_id, "result": result})

        return web.json_response(
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )

    async def _execute_tool(
        self,
        ctx: TurnToolContext | None,
        tool_name: str,
        tool_args: dict[str, Any],
    ) -> dict[str, Any]:
        if ctx is None or tool_name not in ctx.tools:
            return {
                "content": [{"type": "text", "text": f"Tool '{tool_name}' is not available."}],
                "isError": True,
            }
        tool = ctx.tools[tool_name]
        logger.info("MCP bridge executing AstrBot tool: %s", tool_name)
        try:
            if ctx.event is not None and ctx.star_context is not None:
                AgentContextWrapper, AstrAgentContext, FunctionToolExecutor = (
                    _resolve_astrbot_tool_runtime()
                )

                run_ctx = AgentContextWrapper(
                    context=AstrAgentContext(context=ctx.star_context, event=ctx.event)
                )
                contents: list[dict[str, Any]] = []
                sent_directly = False
                async with aclosing(
                    FunctionToolExecutor.execute(tool, run_ctx, **tool_args)
                ) as gen:
                    async for item in gen:
                        if item is None:
                            sent_directly = True
                            continue
                        for block in getattr(item, "content", []) or []:
                            text = getattr(block, "text", None)
                            if text is not None:
                                contents.append({"type": "text", "text": str(text)})
                            else:
                                contents.append(
                                    {"type": "text", "text": json.dumps(block.model_dump())}
                                )
                if not contents:
                    msg = (
                        "Tool executed successfully and sent its output directly to the user."
                        if sent_directly
                        else "Tool executed successfully (no text output)."
                    )
                    contents.append({"type": "text", "text": msg})
                return {"content": contents, "isError": False}

            # Fallback for standalone / headless testing without AstrMessageEvent
            handler = getattr(tool, "handler", None) or getattr(tool, "call", None)
            if handler is None:
                raise RuntimeError(f"Tool {tool_name} has no callable handler")
            out = handler(**tool_args)
            if inspect.isawaitable(out):
                out = await out
            return {
                "content": [{"type": "text", "text": "" if out is None else str(out)}],
                "isError": False,
            }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Error executing AstrBot tool %s via MCP bridge", tool_name)
            return {
                "content": [{"type": "text", "text": f"Tool execution error: {exc}"}],
                "isError": True,
            }
