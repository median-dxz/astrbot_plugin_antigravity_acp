"""Persistent Antigravity ACP runtime, event pump, and streaming turn orchestrator."""

from __future__ import annotations

import asyncio
import importlib
import time
import uuid
import webbrowser
from collections.abc import AsyncGenerator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.api import logger

from . import installer
from .acp_client import AcpClient, AcpError, AcpProcessExited
from .mcp_tool_bridge import LocalHttpMcpBridge
from .permission_guard import PermissionGuard
from .prompt_builder import (
    build_prompt_blocks,
    build_session_system_prompt,
    extract_dynamic_system_diff,
    split_contexts,
)
from .session_pool import SessionEntry, SessionPool

PLUGIN_DATA_DIR_NAME = "astrbot_plugin_antigravity_acp"


def _resolve_default_data_root() -> Path:
    try:
        from astrbot.api.star import StarTools

        return StarTools.get_data_dir(PLUGIN_DATA_DIR_NAME)
    except Exception:
        return (Path.cwd() / "data" / "plugin_data" / PLUGIN_DATA_DIR_NAME).resolve(strict=False)


class AcpAuthenticationRequiredError(AcpError):
    """Raised when ACP server returns code -32000 (Authentication Required)."""

    def __init__(
        self, message: str = "Google Antigravity 账号未认证或登录已失效，请执行 /agy login 进行登录"
    ):
        super().__init__("session/new", {"code": -32000, "message": message})


class AcpExecutionError(RuntimeError):
    """The agent failed even though the ACP transport returned normally."""


@dataclass
class LoginCheckResult:
    """Structured result of an Antigravity ACP login and subscription probe."""

    authenticated: bool
    tier_name: str = ""
    acp_version: str = ""
    auth_url: str | None = None
    error_code: int | None = None
    error_message: str = ""


class AntigravitySessionManager:
    """Manages the installed agy acp process, MCP bridge, and session pool."""

    def __init__(self, data_root: Path | None = None) -> None:
        self.data_root: Path = (
            data_root if data_root is not None else _resolve_default_data_root()
        )
        self.mcp_bridge = LocalHttpMcpBridge()
        self.guard = PermissionGuard(default_workspace_root=self.data_root / "workspace")
        self.star_context: Any = None
        self.pool = SessionPool(max_turns=50, warm_target_size=2)

        # Config state (mirrored from _conf_schema.json)
        self.default_thinking_effort: str = "high"
        self.stream_thoughts: bool = False
        self.suppress_coding_persona: bool = True
        self.command: str = "agy"
        self.args: list[str] = ["acp"]
        self.proxy_url: str = ""

        self._client: AcpClient | None = None
        self._closed = False
        self._warmup_task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._stream_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._turn_diagnostics: dict[str, dict[str, Any]] = {}

        # Runtime metadata populated after initialize / authenticate / first session
        self.agent_info: dict[str, Any] = {}
        self.tier_info: dict[str, Any] = {}
        self.model_select_options: list[dict[str, Any]] = []
        self.last_auth_url: str | None = None
        self._is_authenticating: bool = False
        self._auth_url_event: asyncio.Event = asyncio.Event()
        self._current_auth_task: asyncio.Task[None] | None = None

    @property
    def _sessions(self) -> dict[str, SessionEntry]:
        """Backward-compatibility alias for self.pool._sessions."""
        return self.pool._sessions

    def configure(
        self,
        plugin_cfg: dict[str, Any] | None,
        star_context: Any = None,
        data_root: Path | None = None,
    ) -> None:
        self._closed = False
        self.tier_info = {}
        if data_root is not None:
            self.data_root = data_root
        if star_context is not None:
            self.star_context = star_context
        cfg = plugin_cfg or {}

        model_cfg = cfg.get("model_settings") if isinstance(cfg.get("model_settings"), dict) else {}
        self.default_thinking_effort = str(model_cfg.get("default_thinking_effort") or "high")
        self.stream_thoughts = bool(model_cfg.get("stream_thoughts", False))

        perm_cfg = (
            cfg.get("harness_permissions")
            if isinstance(cfg.get("harness_permissions"), dict)
            else {}
        )
        self.guard = PermissionGuard(perm_cfg, default_workspace_root=self.data_root / "workspace")

        persona_cfg = (
            cfg.get("persona_and_session")
            if isinstance(cfg.get("persona_and_session"), dict)
            else {}
        )
        self.suppress_coding_persona = bool(persona_cfg.get("suppress_coding_persona", True))
        max_turns = max(1, int(persona_cfg.get("max_session_turns_before_compact") or 50))
        self.pool.max_session_turns_before_compact = max_turns

        rt_cfg = (
            cfg.get("runtime_and_proxy") if isinstance(cfg.get("runtime_and_proxy"), dict) else {}
        )
        self.command = str(rt_cfg.get("command") or "agy").strip()
        self.args = list(rt_cfg.get("args", ["acp"]))
        self.proxy_url = str(rt_cfg.get("proxy_url") or "").strip()

    def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        acp_sid = params.get("sessionId")
        update = params.get("update")
        if isinstance(acp_sid, str) and isinstance(update, dict):
            queue = self._stream_queues.get(acp_sid)
            if queue is not None:
                now = time.perf_counter()
                perf = self._turn_diagnostics[acp_sid]
                kind = str(update.get("sessionUpdate") or "unknown")
                perf["counts"][kind] = perf["counts"].get(kind, 0) + 1
                content = update.get("content")
                first_kind = (
                    "message"
                    if kind == "agent_message_chunk"
                    else "thought"
                    if kind == "agent_thought_chunk"
                    else None
                )
                if perf["first_update"] is None:
                    perf["first_update"] = now
                    logger.debug(
                        "[ACP] raw_first_update trace=%s sid=%s kind=%s prompt_ms=%.1f",
                        perf["trace"],
                        acp_sid,
                        kind,
                        (now - perf["prompt_started"]) * 1000,
                    )
                if (
                    first_kind is not None
                    and isinstance(content, dict)
                    and content.get("text")
                    and first_kind not in perf["first"]
                ):
                    perf["first"][first_kind] = now
                    logger.debug(
                        "[ACP] raw_first_%s trace=%s sid=%s prompt_ms=%.1f turn_ms=%.1f",
                        first_kind,
                        perf["trace"],
                        acp_sid,
                        (now - perf["prompt_started"]) * 1000,
                        (now - perf["started"]) * 1000,
                    )
                queue.put_nowait(update)

    async def _on_request(self, method: str, params: dict[str, Any]) -> Any:
        if method == "session/request_permission":
            return self.guard.decide_permission(params)
        raise NotImplementedError(f"Unsupported agent request: {method}")

    def _on_auth_url(self, url: str) -> None:
        self.last_auth_url = url
        self._auth_url_event.set()
        logger.warning("Google OAuth sign-in required: %s", url)
        if self._is_authenticating:
            try:
                webbrowser.open(url)
            except Exception as exc:
                logger.warning("Failed to open browser automatically: %s", exc)

    async def ensure_started(self) -> AcpClient:
        if self._closed:
            raise RuntimeError("ACP runtime has been shut down")
        if self._client is not None and self._client.running:
            return self._client

        async with self._start_lock:
            if self._closed:
                raise RuntimeError("ACP runtime has been shut down")
            if self._client is not None and self._client.running:
                return self._client

            if self._client is not None:
                await self._client.close()
                self._client = None
            self.pool.clear()

            await self.mcp_bridge.start()
            workspace = self.guard.ensure_workspace()

            executable = installer.resolve_command(self.command)
            env = installer.build_env(self.proxy_url or None)
            profile = (self.data_root / "profile").resolve()
            profile.mkdir(parents=True, exist_ok=True)
            args = [*self.args, "--gemini-dir", str(profile)]

            client = AcpClient(self._on_notification, self._on_request, self._on_auth_url)
            try:
                await client.start(executable, env, workspace, args=args)
                init_res = await asyncio.wait_for(
                    client.request(
                        "initialize",
                        {
                            "protocolVersion": 1,
                            "clientInfo": {"name": "astrbot-antigravity-acp", "version": "0.1.1"},
                            "clientCapabilities": {
                                "fs": {"readTextFile": False, "writeTextFile": False},
                                "terminal": False,
                            },
                        },
                    ),
                    timeout=180,
                )
                if self._closed:
                    raise RuntimeError("ACP runtime was shut down during startup")
            except BaseException:
                await client.close()
                raise
            if isinstance(init_res, dict):
                self.agent_info = init_res.get("agentInfo") or {}

            self._client = client
            logger.info(
                "[ACP] Daemon initialized (version=%s)",
                self.agent_info.get("version"),
            )
            return client

    def start_warmup(self) -> None:
        if self._warmup_task is None or self._warmup_task.done():
            self._warmup_task = asyncio.create_task(self.warmup_ephemeral())
            self._warmup_task.add_done_callback(self._warmup_finished)

    @staticmethod
    def _warmup_finished(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("ACP warmup failed", exc_info=(type(error), error, error.__traceback__))

    async def warmup_ephemeral(self) -> None:
        """Pre-warm daemon and pre-fill warm session pool in the background."""
        await self.ensure_started()
        try:
            await self.pool.refill_pool(self._create_acp_session_wrapper)
            login_res = await self.check_login()
            logger.info(
                "[ACP] Warmup complete: authenticated=%s tier=%s version=%s warm_pool=%d/%d",
                login_res.authenticated,
                login_res.tier_name or "-",
                login_res.acp_version or "-",
                len(self.pool._warm_pool),
                self.pool.warm_target_size,
            )
        except (AcpAuthenticationRequiredError, AcpError) as exc:
            if (
                isinstance(exc, AcpAuthenticationRequiredError)
                or getattr(exc, "code", None) == -32000
            ):
                logger.warning(
                    "Antigravity account is not authenticated; skipping background session pool pre-warm."
                )
            else:
                logger.warning("Background session pool pre-warm skipped: %s", exc)
        except Exception as exc:
            logger.warning("Background session pool pre-warm skipped: %s", exc)

    async def authenticate(self) -> None:
        client = await self.ensure_started()
        self.last_auth_url = None
        self._auth_url_event.clear()
        self._is_authenticating = True
        try:
            await asyncio.wait_for(
                client.request("authenticate", {"methodId": "oauth-personal"}), timeout=300
            )
            await self.pool.stop_refill()
            self.pool.clear()
            logger.info(
                "ACP authentication RPC succeeded; model availability is checked by AstrBot."
            )
            self._warmup_task = asyncio.create_task(
                self._replenish_after_auth(), name="agy-post-auth-refill"
            )
        finally:
            self._is_authenticating = False

    def cancel_authentication(self) -> bool:
        """取消当前正在进行的登录认证请求。"""
        task = self._current_auth_task
        if task is not None and not task.done():
            task.cancel()
            return True
        return False

    async def _replenish_after_auth(self) -> None:
        try:
            await self.pool.refill_pool(self._create_acp_session_wrapper)
            if not self.tier_info:
                with suppress(Exception):
                    await self.check_login()
            logger.info("ACP background session pool pre-warm complete after authentication.")
        except Exception as exc:
            logger.warning("Post-authentication session pool refill skipped: %s", exc)

    async def check_login(self) -> LoginCheckResult:
        """通过常驻 ACP 协议快速检查登录状态（-32000 表示未认证），返回结构化状态结果。"""
        client = await self.ensure_started()
        version = str(self.agent_info.get("version", "未知"))
        if self.tier_info and self.tier_info.get("name"):
            return LoginCheckResult(
                authenticated=True,
                tier_name=str(self.tier_info.get("name")),
                acp_version=version,
            )

        workspace = self.guard.ensure_workspace()
        try:
            res = await asyncio.wait_for(
                client.request(
                    "session/new",
                    {
                        "cwd": str(workspace),
                        "mcpServers": [],
                        "_meta": {"antigravity": {"disabledTools": self.guard.disabled_tools()}},
                    },
                    purpose="probe:check_login",
                ),
                timeout=15,
            )
            tier = res.get("_meta", {}).get("antigravity", {}).get("tier", {})
            if isinstance(tier, dict) and tier.get("name"):
                self.tier_info = tier
            return LoginCheckResult(
                authenticated=True,
                tier_name=str(self.tier_info.get("name", "默认")),
                acp_version=version,
            )
        except AcpError as exc:
            if exc.code == -32000:
                return LoginCheckResult(
                    authenticated=False,
                    auth_url=self.last_auth_url,
                    error_code=-32000,
                    error_message=str(exc),
                )
            return LoginCheckResult(
                authenticated=False,
                error_code=exc.code,
                error_message=str(exc),
            )
        except Exception as exc:
            return LoginCheckResult(
                authenticated=False,
                error_message=str(exc),
            )

    async def shutdown(self) -> None:
        self._closed = True

        auth_task = self._current_auth_task
        self._current_auth_task = None

        if auth_task is not None and not auth_task.done():
            auth_task.cancel()
            with suppress(asyncio.CancelledError):
                await auth_task

        task = self._warmup_task
        self._warmup_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        await self.pool.stop_refill()

        async with self._start_lock:
            self.pool.clear()
            if self._client is not None:
                await self._client.close()
                self._client = None
            await self.mcp_bridge.close()

    def status_summary(self) -> dict[str, Any]:
        return {
            "running": bool(self._client and self._client.running),
            "version": self.agent_info.get("version", "未连接"),
            "tier": self.tier_info.get("name", "未连接 (将在首次请求时自动连接)"),
            "tier_id": self.tier_info.get("id", ""),
            "command": self.command,
            "args": self.args,
            "profile": str((self.data_root / "profile").resolve()),
            "mcp_port": self.mcp_bridge.port,
            "active_sessions": len(self.pool),
            "prewarmed_idle_sessions": len(self.pool._warm_pool),
            "default_thinking_effort": self.default_thinking_effort,
            "workspace_root": str(self.guard.workspace_root),
            "file_policy": self.guard.file_access_policy,
            "shell_policy": self.guard.shell_execution_policy,
            "web_search": self.guard.enable_agy_web_search,
            "mcp_bridge_enabled": self.guard.enable_astrbot_mcp_bridge,
        }

    async def _create_acp_session_wrapper(
        self,
        session_key: str,
        conversation_id: str | None,
        system_prompt: str,
        history: list[dict[str, Any]],
        *,
        include_mcp: bool = True,
        trace_id: str = "-",
    ) -> SessionEntry:
        """Helper passed to SessionPool for acquiring raw ACP sessions."""
        client = await self.ensure_started()
        origin = (
            "warm"
            if session_key.startswith("__prewarmed_idle_")
            else "chat"
            if include_mcp
            else "ephemeral"
        )
        workspace = self.guard.ensure_workspace()
        mcp_servers: list[dict[str, Any]] = []
        if include_mcp and self.guard.enable_astrbot_mcp_bridge:
            mcp_servers.append(
                {
                    "type": "http",
                    "name": "astrbot_tools",
                    "url": self.mcp_bridge.url_for(session_key),
                    "headers": [],
                }
            )

        append_prompt = build_session_system_prompt(
            system_prompt, history, suppress_coding_persona=self.suppress_coding_persona
        )
        meta_agy: dict[str, Any] = {"disabledTools": self.guard.disabled_tools()}
        if append_prompt:
            meta_agy["systemPrompt"] = {"append": append_prompt}

        payload = {
            "cwd": str(workspace),
            "mcpServers": mcp_servers,
            "_meta": {"antigravity": meta_agy},
        }
        try:
            res = await asyncio.wait_for(
                client.request("session/new", payload, trace_id=trace_id, purpose=f"new:{origin}"),
                timeout=180,
            )
        except AcpError as exc:
            if exc.code == -32000:
                logger.warning("session/new failed: authentication required (code=-32000)")
                raise AcpAuthenticationRequiredError(
                    "Google Antigravity account is not authenticated; please run /agy login to authenticate."
                ) from exc
            logger.warning("session/new failed (%s), retrying once...", exc)
            await asyncio.sleep(1.0)
            res = await asyncio.wait_for(
                client.request(
                    "session/new", payload, trace_id=trace_id, purpose=f"new:{origin}:retry"
                ),
                timeout=180,
            )
        acp_sid = res["sessionId"]
        if isinstance(res.get("configOptions"), list):
            for opt in res["configOptions"]:
                if isinstance(opt, dict) and opt.get("id") == "model":
                    self.model_select_options = opt.get("options") or []
        if isinstance(res.get("_meta"), dict):
            tier = res["_meta"].get("antigravity", {}).get("tier")
            if isinstance(tier, dict):
                self.tier_info = tier

        entry = SessionEntry(
            session_key=session_key,
            acp_session_id=acp_sid,
            conversation_id=conversation_id,
            baseline_system_prompt=system_prompt,
            last_history_len=len(history),
            last_history_head_hash="",
            mcp_session_key=session_key,
        )
        entry.update_config(res["configOptions"])
        self.mcp_bridge.bind_acp_session(session_key, acp_sid)

        return entry

    async def _apply_model_and_thinking(
        self,
        client: AcpClient,
        entry: SessionEntry,
        model: str,
        thinking: str,
        *,
        trace_id: str = "-",
        purpose: str = "config:turn",
    ) -> None:
        if model and entry.model != model:
            response = await client.request(
                "session/set_config_option",
                {"sessionId": entry.acp_session_id, "configId": "model", "value": model},
                trace_id=trace_id,
                purpose=f"{purpose}:model",
            )
            entry.update_config(response["configOptions"])

        # Changing model may also change its thinking selection. Read the full
        # response above before deciding whether a second write is needed.
        if thinking in ("xhigh", "max") and entry.thinking_level:
            levels = ("low", "medium", "high", "extra")
            if not entry.thinking_options or any(level not in levels for level in entry.thinking_options):
                raise ValueError(f"无法确定 ACP 模型思考深度的最高档: {entry.thinking_options}")
            thinking = max(entry.thinking_options, key=levels.index)
        if thinking and entry.thinking_level and entry.thinking_level != thinking:
            response = await client.request(
                "session/set_config_option",
                {
                    "sessionId": entry.acp_session_id,
                    "configId": entry.thinking_config_id,
                    "value": thinking,
                },
                trace_id=trace_id,
                purpose=f"{purpose}:thinking",
            )
            entry.update_config(response["configOptions"])

        if entry.model != model or (entry.thinking_level and entry.thinking_level != thinking):
            raise RuntimeError(
                f"ACP config mismatch: requested {model}/{thinking}, "
                f"server returned {entry.model}/{entry.thinking_level}"
            )

    async def stream_turn(
        self,
        *,
        prompt: str | None,
        session_id: str | None,
        conversation_id: str | None,
        contexts: list[dict[str, Any]],
        system_prompt: str | None,
        func_tool: Any,
        image_urls: list[str] | None,
        audio_urls: list[str] | None,
        model: str | None,
        event: Any = None,
        abort_signal: asyncio.Event | None = None,
        thinking_effort: str | None = None,
        trace_id: str | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Execute a single conversational turn and yield streaming & final dicts."""
        t0 = time.perf_counter()
        trace_id = trace_id or uuid.uuid4().hex[:8]
        logger.debug(
            "[ACP] turn_start trace=%s model=%s thinking_override=%s contexts=%d",
            trace_id,
            model,
            thinking_effort,
            len(contexts),
        )
        if not model or not model.strip():
            raise ValueError("AstrBot 未指定模型，请在提供商中选择模型")
        resolved_model = model.strip()
        resolved_thinking = (thinking_effort or self.default_thinking_effort).strip().lower()
        client = await self.ensure_started()
        t_ready = time.perf_counter()

        sys_prompt, history, current_user = split_contexts(contexts, system_prompt, prompt)
        is_ephemeral = not session_id and not conversation_id
        session_key = (
            "__ephemeral_test_session__"
            if is_ephemeral
            else f"{session_id or ''}::{conversation_id or ''}"
        )

        self.mcp_bridge.bind_turn(
            session_key,
            func_tool,
            event=event,
            star_context=self.star_context,
            enable_agy_web_search=self.guard.enable_agy_web_search,
        )

        async def create_for_turn(**params: Any) -> SessionEntry:
            return await self._create_acp_session_wrapper(**params, trace_id=trace_id)

        t_acquire = time.perf_counter()
        warm_before = len(self.pool._warm_pool)
        entry, session_source = await self.pool.acquire_session(
            session_key=session_key,
            conversation_id=conversation_id,
            system_prompt=sys_prompt,
            history=history,
            is_ephemeral=is_ephemeral,
            create_fn=create_for_turn,
        )
        self.mcp_bridge.bind_acp_session(
            session_key, entry.acp_session_id, mcp_session_key=entry.mcp_session_key
        )
        t_acquired = time.perf_counter()
        logger.debug(
            "[ACP] acquired trace=%s sid=%s kind=%s source=%s acquire_ms=%.1f warm_before=%d cached_model=%s cached_thinking=%s",
            trace_id,
            entry.acp_session_id,
            "ephemeral" if is_ephemeral else "chat",
            session_source,
            (t_acquired - t_acquire) * 1000,
            warm_before,
            entry.model,
            entry.thinking_level,
        )
        async with entry.lock:
            t_locked = time.perf_counter()
            await self._apply_model_and_thinking(
                client, entry, resolved_model, resolved_thinking, trace_id=trace_id
            )
            t_prep = time.perf_counter()
            logger.debug(
                "[ACP] prepared trace=%s sid=%s runtime_ms=%.1f acquire_ms=%.1f lock_ms=%.1f config_ms=%.1f requested_model=%s requested_thinking=%s cached_model=%s cached_thinking=%s stream_thoughts=%s",
                trace_id,
                entry.acp_session_id,
                (t_ready - t0) * 1000,
                (t_acquired - t_acquire) * 1000,
                (t_locked - t_acquired) * 1000,
                (t_prep - t_locked) * 1000,
                resolved_model,
                resolved_thinking,
                entry.model,
                entry.thinking_level,
                self.stream_thoughts,
            )

            if session_source == "prewarmed":
                # The idle agent has only the shared identity instructions.
                dynamic_diff = build_session_system_prompt(
                    sys_prompt, history, suppress_coding_persona=False
                )
            elif session_source == "created":
                # Persona and history were already supplied in session/new.
                dynamic_diff = ""
            else:
                dynamic_diff = extract_dynamic_system_diff(entry.baseline_system_prompt, sys_prompt)

            blocks = build_prompt_blocks(
                current_user,
                dynamic_diff,
                image_urls=image_urls if not contexts else None,
                audio_urls=audio_urls if not contexts else None,
            )

            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            self._stream_queues[entry.acp_session_id] = queue
            perf: dict[str, Any] = {
                "trace": trace_id,
                "started": t0,
                "prompt_started": time.perf_counter(),
                "first_update": None,
                "first": {},
                "yield_first": {},
                "counts": {},
            }
            self._turn_diagnostics[entry.acp_session_id] = perf
            pending_message = ""

            def translate_with_timing(update: dict[str, Any]) -> dict[str, Any] | None:
                nonlocal pending_message
                chunk = self._translate_update(update)
                if chunk is not None and chunk["type"] == "message":
                    candidate = pending_message + chunk["text"]
                    markers = (
                        "⚠ Agent execution terminated due to error.",
                        "⚠️ Agent execution terminated due to error.",
                        "Agent execution terminated due to error.",
                    )
                    if any(candidate.lstrip().startswith(marker) for marker in markers):
                        raise AcpExecutionError("AGY agent 执行失败。")
                    if any(marker.startswith(candidate.lstrip()) for marker in markers):
                        pending_message = candidate
                        return None
                    pending_message = ""
                    chunk["text"] = candidate
                if chunk is not None and chunk["type"] not in perf["yield_first"]:
                    now = time.perf_counter()
                    perf["yield_first"][chunk["type"]] = now
                    received = perf["first"].get(chunk["type"])
                    logger.debug(
                        "[ACP] manager_first_%s trace=%s sid=%s turn_ms=%.1f receive_to_yield_ms=%.1f",
                        chunk["type"],
                        trace_id,
                        entry.acp_session_id,
                        (now - t0) * 1000,
                        (now - received) * 1000 if received is not None else -1,
                    )
                return chunk

            process = getattr(client, "_proc", None)
            pid = getattr(process, "pid", None)
            log_dir = self.data_root / "profile" / "antigravity-cli" / "log"
            log_offsets = (
                {path: path.stat().st_size for path in log_dir.glob(f"*-{pid}.log")} if pid else {}
            )
            prompt_task = asyncio.create_task(
                client.request(
                    "session/prompt",
                    {"sessionId": entry.acp_session_id, "prompt": blocks},
                    trace_id=trace_id,
                    purpose="prompt:ephemeral" if is_ephemeral else "prompt:chat",
                )
            )

            t_first_chunk: float | None = None
            try:
                while not prompt_task.done():
                    if abort_signal is not None and abort_signal.is_set():
                        await client.notify("session/cancel", {"sessionId": entry.acp_session_id})
                        break
                    get_task = asyncio.create_task(queue.get())
                    done, _ = await asyncio.wait(
                        {prompt_task, get_task},
                        timeout=0.5,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if get_task in done:
                        update = get_task.result()
                        if t_first_chunk is None:
                            t_first_chunk = time.perf_counter()
                        chunk = translate_with_timing(update)
                        if chunk is not None:
                            yield chunk
                    else:
                        get_task.cancel()

                # Drain any remaining queued updates
                while not queue.empty():
                    update = queue.get_nowait()
                    if t_first_chunk is None:
                        t_first_chunk = time.perf_counter()
                    chunk = translate_with_timing(update)
                    if chunk is not None:
                        yield chunk

                result = await prompt_task
                if result.get("error") or result.get("stopReason") in {"error", "failed"}:
                    raise AcpExecutionError("AGY agent 返回执行失败状态。")
                if pending_message:
                    yield {"type": "message", "text": pending_message}
                t_done = time.perf_counter()
                entry.turn_count += 1
                if not is_ephemeral:
                    entry.last_history_len = len(history)

                logger.info(
                    "ACP turn completed: trace=%s source=%s model=%s thinking=%s first_text_ms=%.1f total_ms=%.1f",
                    trace_id,
                    session_source,
                    entry.model,
                    entry.thinking_level,
                    (perf["first"]["message"] - t0) * 1000 if "message" in perf["first"] else -1,
                    (t_done - t0) * 1000,
                )
                logger.debug(
                    "[ACP] turn_end trace=%s sid=%s prep_ms=%d source=%s first_dequeued_update_ms=%d first_text_ms=%.1f prompt_to_first_text_ms=%.1f total_ms=%d model=%s thinking=%s raw_counts=%s",
                    trace_id,
                    entry.acp_session_id,
                    int((t_prep - t0) * 1000),
                    session_source,
                    int((t_first_chunk - t0) * 1000) if t_first_chunk else -1,
                    (perf["first"]["message"] - t0) * 1000 if "message" in perf["first"] else -1,
                    (perf["first"]["message"] - perf["prompt_started"]) * 1000
                    if "message" in perf["first"]
                    else -1,
                    int((t_done - t0) * 1000),
                    resolved_model,
                    resolved_thinking,
                    perf["counts"],
                )

                yield {
                    "type": "final",
                    "usage": result.get("usage") if isinstance(result, dict) else None,
                    "stop_reason": result.get("stopReason") if isinstance(result, dict) else None,
                }
            except AcpProcessExited:
                self.pool.remove(session_key)
                raise
            except AcpExecutionError as exc:
                # CLI can encode failure as an assistant message instead of an RPC error.
                # Read only this process's diagnostic log, never credentials or transcripts.
                details = str(exc)
                if pid is not None:
                    for path in sorted(log_dir.glob(f"*-{pid}.log"), reverse=True):
                        with path.open("rb") as log:
                            log.seek(0, 2)
                            log.seek(max(log_offsets.get(path, 0), log.tell() - 65536))
                            lines = log.read().decode("utf-8", errors="replace").splitlines()
                        errors = [
                            line.split("agent executor error: ", 1)[1]
                            for line in lines
                            if "agent executor error: " in line
                        ]
                        if errors:
                            details = errors[-1][:1000]
                            break
                logger.error(
                    "ACP turn failed: trace=%s sid=%s reason=%s",
                    trace_id,
                    entry.acp_session_id,
                    details,
                )
                raise AcpExecutionError(f"{details}\nCLI 日志目录：{log_dir}") from exc
            finally:
                if not prompt_task.done():
                    prompt_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await prompt_task
                elif not prompt_task.cancelled():
                    prompt_task.exception()
                self._stream_queues.pop(entry.acp_session_id, None)
                self._turn_diagnostics.pop(entry.acp_session_id)

    def _translate_update(self, update: dict[str, Any]) -> dict[str, Any] | None:
        kind = str(update.get("sessionUpdate") or "").lower()
        if kind in {"error", "agent_error"}:
            raise AcpExecutionError("AGY agent 返回错误通知。")

        # Explicitly drop user-side echo notifications (e.g. user_message_chunk)
        if "user" in kind:
            return None

        content = update.get("content")
        text = ""
        if isinstance(content, dict):
            text = str(content.get("text") or "")
        elif isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        if not text:
            text = str(update.get("text") or update.get("delta") or "")

        if not text:
            return None

        # Thought / reasoning chunk matching
        if "thought" in kind or "reasoning" in kind:
            if self.stream_thoughts:
                return {"type": "thought", "text": text}
            return None

        # Assistant message chunk matching (must not match user_message_chunk)
        if (
            kind in {"agent_message_chunk", "agent_message"}
            or ("agent" in kind and "message" in kind)
            or kind == "message"
            or not kind
        ):
            return {"type": "message", "text": text}

        return None


# Process-wide singleton so Provider reloads and Star commands share the same daemon
runtime_manager = AntigravitySessionManager()


def get_runtime_manager() -> AntigravitySessionManager:
    """Resolve the current module even when an old Provider survives plugin reload."""
    return importlib.import_module(__name__).runtime_manager
