"""Minimal ACP (Agent Client Protocol) JSON-RPC 2.0 client over a child process' stdio (NDJSON)."""

from __future__ import annotations

import asyncio
import collections
import itertools
import json
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import psutil
from astrbot.api import logger

AUTH_URL_PREFIX = "Open the following link to authenticate the ACP server: "
MAX_LINE_BYTES = 16 * 1024 * 1024

NotificationHandler = Callable[[str, dict[str, Any]], None]
RequestHandler = Callable[[str, dict[str, Any]], Awaitable[Any]]


class AcpError(Exception):
    def __init__(self, method: str, error: dict[str, Any]):
        self.method = method
        self.code = error.get("code")
        self.data = error.get("data")
        super().__init__(f"{method} failed [{self.code}]: {error.get('message')} {self.data or ''}")


class AcpProcessExited(Exception):
    pass


class AcpClient:
    def __init__(
        self,
        on_notification: NotificationHandler,
        on_request: RequestHandler,
        on_auth_url: Callable[[str], None],
    ):
        self._on_notification = on_notification
        self._on_request = on_request
        self._on_auth_url = on_auth_url
        self._proc: asyncio.subprocess.Process | None = None
        self._ids = itertools.count(1)
        self._pending: dict[int, tuple[str, asyncio.Future[Any]]] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._write_lock = asyncio.Lock()
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=200)

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self, executable: Path, env: dict[str, str], cwd: Path, *, args: list[str]) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            str(executable),
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=str(cwd),
            limit=MAX_LINE_BYTES,
        )
        logger.info("Antigravity CLI started: command=%s args=%s pid=%s", executable, args, self._proc.pid)
        self._tasks = [
            asyncio.create_task(self._read_stdout()),
            asyncio.create_task(self._read_stderr()),
        ]

    async def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.returncode is None:
            # Agent workers may hold the stdio pipes after the front process exits.
            tree = [psutil.Process(proc.pid), *psutil.Process(proc.pid).children(recursive=True)]
            proc.stdin.close()  # type: ignore[union-attr]
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                for p in tree:
                    try:
                        p.kill()
                    except psutil.NoSuchProcess:
                        pass
                await proc.wait()
        for task in self._tasks:
            task.cancel()
        self._fail_pending(AcpProcessExited(f"exit code {proc.returncode}"))
        logger.info("Antigravity CLI exited, code=%s", proc.returncode)

    async def request(
        self, method: str, params: dict[str, Any], *, trace_id: str = "-", purpose: str = "-"
    ) -> Any:
        msg_id = next(self._ids)
        started = time.perf_counter()
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = (method, future)
        logger.debug(
            "[ACP] rpc_start trace=%s rpc=%d purpose=%s method=%s sid=%s pending=%d",
            trace_id, msg_id, purpose, method, params.get("sessionId", "-"), len(self._pending),
        )
        sent: float | None = None
        outcome = "error_or_cancelled"
        try:
            await self._send({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
            sent = time.perf_counter()
            result = await future
            outcome = "ok"
            if method in {"session/new", "session/set_config_option"} and isinstance(result, dict):
                config = {o["id"]: o.get("currentValue") for o in result.get("configOptions", [])}
                sid = result.get("sessionId", params.get("sessionId", "-"))
                thinking = config.get("thought_level") or config.get("thinking_level") or "-"
                if method == "session/new":
                    logger.info(
                        "[ACP] session_created purpose=%s rpc=%d trace=%s sid=%s model=%s thinking=%s mode=%s",
                        purpose, msg_id, trace_id, sid,
                        config.get("model", "-"), thinking, config.get("mode", "-"),
                    )
                else:
                    logger.info(
                        "[ACP] config_updated purpose=%s rpc=%d trace=%s sid=%s change=%s->%s model=%s thinking=%s",
                        purpose, msg_id, trace_id, sid,
                        params.get("configId", "-"), params.get("value", "-"),
                        config.get("model", "-"), thinking,
                    )
            return result
        finally:
            ended = time.perf_counter()
            logger.debug(
                "[ACP] rpc_end trace=%s rpc=%d method=%s outcome=%s total_ms=%.1f wait_ms=%.1f",
                trace_id, msg_id, method, outcome, (ended - started) * 1000,
                (ended - sent) * 1000 if sent is not None else -1,
            )

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _send(self, message: dict[str, Any]) -> None:
        if not self.running:
            raise AcpProcessExited("Antigravity CLI is not running")
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        async with self._write_lock:
            self._proc.stdin.write(data)  # type: ignore[union-attr]
            await self._proc.stdin.drain()  # type: ignore[union-attr]

    def _fail_pending(self, exc: Exception) -> None:
        for _, future in self._pending.values():
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()

    async def _read_stdout(self) -> None:
        stdout = self._proc.stdout  # type: ignore[union-attr]
        while line := await stdout.readline():
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not text:
                continue
            if text.startswith(AUTH_URL_PREFIX):
                self._on_auth_url(text[len(AUTH_URL_PREFIX) :].strip())
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                logger.debug("Ignoring non-JSON CLI stdout (chars=%d)", len(text))
                continue
            self._dispatch(message)
        self._fail_pending(AcpProcessExited("Antigravity CLI stdout closed"))

    async def _read_stderr(self) -> None:
        stderr = self._proc.stderr  # type: ignore[union-attr]
        while line := await stderr.readline():
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            self.stderr_tail.append(text)
            # Record traceback locations at DEBUG without source lines, payloads or locals.
            frame = re.match(r'^\s*File "([^"]+)", line (\d+), in ([\w.<>]+)\s*$', text)
            if frame:
                logger.debug(
                    "[ACP] server_frame file=%s line=%s function=%s", *frame.groups()
                )
            exception = re.match(
                r"^(?:[\w.]+\.)?(IncompleteRead|TimeoutError|ConnectionResetError|URLError|HTTPError):",
                text,
            )
            if exception:
                logger.warning("[ACP] server_exception type=%s", exception.group(1))
            rebuild = re.search(r"Rebuilding agent for session ([\w-]+): ([\w.-]+) -> ([\w.-]+)", text)
            if rebuild:
                logger.debug(
                    "[ACP] server_rebuild sid=%s from=%s to=%s",
                    *rebuild.groups(),
                )
            if text.startswith(AUTH_URL_PREFIX):
                self._on_auth_url(text[len(AUTH_URL_PREFIX) :].strip())

    def _dispatch(self, message: dict[str, Any]) -> None:
        if "method" not in message:
            method, future = self._pending.pop(message["id"])
            if future.cancelled():
                return
            if "error" in message:
                future.set_exception(AcpError(method, message["error"]))
            else:
                future.set_result(message.get("result"))
            return
        if "id" in message:
            self._tasks.append(asyncio.create_task(self._answer(message)))
        else:
            self._on_notification(message["method"], message.get("params") or {})

    async def _answer(self, message: dict[str, Any]) -> None:
        try:
            result = await self._on_request(message["method"], message.get("params") or {})
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        except Exception as exc:
            logger.exception("Error handling agent request %s", message["method"])
            reply = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32603, "message": str(exc)},
            }
        await self._send(reply)
