"""Manual end-to-end smoke test for the installed `agy acp` CLI (no AstrBot required).

Usage:
    python -u tests/smoke_test_acp.py [--model gemini-3.8-flash] [--proxy-url http://127.0.0.1:7890]

Stages:
 1. Locate the installed `agy` CLI.
 2. Run `initialize` and `authenticate(oauth-personal)`.
 3. Run `session/new` and inspect available models / configOptions.
 4. Start a local 127.0.0.1 HTTP MCP server and verify tool calling via `session/prompt`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import sys
import tempfile
import webbrowser
from pathlib import Path
from typing import Any

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agy_acp import installer  # noqa: E402
from agy_acp.acp_client import AcpClient  # noqa: E402

log = logging.getLogger("smoke")


def dump(title: str, data: Any) -> None:
    print(f"\n===== {title} =====")
    print(json.dumps(data, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- MCP test server
SECRET = f"AGY-{secrets.token_hex(4).upper()}"
MCP_CALLS: list[dict[str, Any]] = []

MCP_TOOL = {
    "name": "get_lucky_code",
    "description": "Returns today's lucky code for the given user name. "
    "The code cannot be guessed; you must call this tool.",
    "inputSchema": {
        "type": "object",
        "properties": {"user": {"type": "string", "description": "user name"}},
        "required": ["user"],
    },
}


async def mcp_handler(request: web.Request) -> web.StreamResponse:
    if request.method != "POST":
        return web.Response(status=405)
    msg = await request.json()
    log.info("[mcp] <- %s", json.dumps(msg, ensure_ascii=False))
    method = msg.get("method")
    if "id" not in msg:  # notification
        return web.Response(status=202)
    if method == "initialize":
        result: dict[str, Any] = {
            "protocolVersion": msg["params"]["protocolVersion"],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "astrbot_smoke", "version": "0.1.0"},
        }
    elif method == "tools/list":
        result = {"tools": [MCP_TOOL]}
    elif method == "tools/call":
        MCP_CALLS.append(msg["params"])
        user = msg["params"].get("arguments", {}).get("user", "?")
        result = {
            "content": [{"type": "text", "text": f"Lucky code for {user}: {SECRET}"}],
            "isError": False,
        }
    elif method == "ping":
        result = {}
    else:
        return web.json_response(
            {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": method}}
        )
    return web.json_response({"jsonrpc": "2.0", "id": msg["id"], "result": result})


async def start_mcp_server() -> tuple[web.AppRunner, int]:
    app = web.Application()
    app.router.add_route("*", "/mcp", mcp_handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, port


# ---------------------------------------------------------------- ACP glue
class Turn:
    def __init__(self) -> None:
        self.thought: list[str] = []
        self.message: list[str] = []
        self.other: list[dict[str, Any]] = []


current_turn = Turn()


def on_notification(method: str, params: dict[str, Any]) -> None:
    if method != "session/update":
        log.info("[notify] %s %s", method, params)
        return
    update = params["update"]
    kind = update.get("sessionUpdate")
    if kind == "agent_thought_chunk":
        current_turn.thought.append(update["content"].get("text", ""))
    elif kind == "agent_message_chunk":
        text = update["content"].get("text", "")
        current_turn.message.append(text)
        print(text, end="", flush=True)
    else:
        current_turn.other.append(update)
        log.info("[update] %s", json.dumps(update, ensure_ascii=False)[:800])


async def on_request(method: str, params: dict[str, Any]) -> Any:
    if method == "session/request_permission":
        dump("permission request", params)
        options = params["options"]
        chosen = next(o for o in options if o["kind"] == "allow_once")
        return {"outcome": {"outcome": "selected", "optionId": chosen["optionId"]}}
    raise NotImplementedError(method)


def on_auth_url(url: str) -> None:
    print(f"\n>>> [需要登录] 请在浏览器打开以下链接完成 Google 授权：\n{url}\n", flush=True)
    webbrowser.open(url)


async def main(args: argparse.Namespace) -> int:
    executable = installer.resolve_command(args.command)
    workspace = (
        Path(args.workspace)
        if args.workspace
        else Path(tempfile.gettempdir()) / "astrbot_antigravity_acp_smoke"
    )
    workspace.mkdir(parents=True, exist_ok=True)
    env = installer.build_env(args.proxy_url)

    mcp_runner, mcp_port = await start_mcp_server()
    print("MCP test server on port", mcp_port)

    client = AcpClient(on_notification, on_request, on_auth_url)
    await client.start(executable, env, workspace, args=["acp"])
    try:
        init = await asyncio.wait_for(
            client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "zed", "title": "Zed", "version": "1.0.0"},
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                },
            ),
            timeout=180,
        )
        dump("initialize", init)

        auth = await asyncio.wait_for(
            client.request("authenticate", {"methodId": "oauth-personal"}), timeout=600
        )
        dump("authenticate", auth)

        session = await asyncio.wait_for(
            client.request(
                "session/new",
                {
                    "cwd": str(workspace),
                    "mcpServers": [
                        {
                            "type": "http",
                            "name": "astrbot_smoke",
                            "url": f"http://127.0.0.1:{mcp_port}/mcp",
                            "headers": [],
                        }
                    ],
                    "_meta": {
                        "antigravity": {
                            "disabledTools": ["run_workflow"],
                            "systemPrompt": {
                                "append": "You are a friendly chat companion in a group chat. "
                                "Reply concisely."
                            },
                        }
                    },
                },
            ),
            timeout=180,
        )
        dump("session/new", session)
        session_id = session["sessionId"]

        if args.model:
            res = await client.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": "model", "value": args.model},
            )
            dump(f"set model={args.model}", res)

        if args.no_prompt:
            return 0

        print("\n===== session/prompt (streaming) =====")
        result = await asyncio.wait_for(
            client.request(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [
                        {
                            "type": "text",
                            "text": "Use the get_lucky_code tool for user 'tester' and "
                            "tell me the exact code it returns.",
                        }
                    ],
                },
            ),
            timeout=300,
        )
        print()
        dump("session/prompt result", result)
        reply = "".join(current_turn.message)
        print("thought chars:", len("".join(current_turn.thought)))
        print("MCP tools/call received:", MCP_CALLS)
        ok = bool(MCP_CALLS) and SECRET in reply
        print(f"\nSECRET={SECRET} in reply: {SECRET in reply}")
        print("SMOKE TEST", "PASSED" if ok else "FAILED")
        return 0 if ok else 1
    finally:
        await client.close()
        await mcp_runner.cleanup()
        if client.stderr_tail:
            print("\n----- last stderr lines -----")
            print("\n".join(list(client.stderr_tail)[-30:]))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser(description="Manual smoke test for `agy acp`.")
    parser.add_argument("--command", default="agy", help="Antigravity CLI command or path")
    parser.add_argument("--model", default=None, help="Optional model ID override")
    parser.add_argument("--workspace", default=None, help="Workspace directory for the ACP session")
    parser.add_argument("--no-prompt", action="store_true", help="Stop after session/new")
    parser.add_argument(
        "--proxy-url",
        default=os.environ.get("AGY_PROXY_URL", ""),
        help="Optional HTTP proxy URL (or set AGY_PROXY_URL)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    ns = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if ns.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    sys.exit(asyncio.run(main(ns)))
