"""Persistent Antigravity ACP runtime, compatibility checks, resume/cleanup, and streaming orchestrator."""

from __future__ import annotations

import asyncio
import importlib
import re
import shutil
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.api import logger

from . import installer
from .acp_client import AcpClient, AcpError, AcpProcessExited
from .mcp_tool_bridge import LocalHttpMcpBridge
from .permission_guard import ASTRBOT_MCP_SERVER_NAME, PermissionDenial, PermissionGuard
from .prompt_builder import (
    HISTORY_COMPRESS_THRESHOLD_BYTES,
    MAX_USER_MESSAGE_BYTES,
    build_prompt_blocks,
    build_session_system_prompt,
    chunk_history_for_compression,
    extract_dynamic_system_diff,
    format_history_for_user_message,
    history_head_hash,
    history_tail_hash,
    render_history_entries,
    split_contexts,
    split_history_for_compression,
    utf8_len,
)
from .session_pool import (
    HISTORY_RESET_REASONS,
    SessionEntry,
    SessionKVStore,
    SessionPool,
    check_history_sync,
)

PLUGIN_DATA_DIR_NAME = "astrbot_plugin_antigravity_acp"

MIN_REQUIRED_AGY_VERSION: tuple[int, int, int] = (1, 5, 0)
MIN_RECOMMENDED_AGY_VERSION: tuple[int, int, int] = (1, 5, 20)

_TEMP_SUMMARIZE_SYSTEM_PROMPT = (
    "You are an objective conversation history summarizer.\n"
    "Summarize the provided conversation segment concisely in the user's primary language.\n"
    "Preserve core topics, user preferences, key facts, conclusions, tool outcomes, and any pending context.\n"
    "Do not greet, do not invent facts, and do not answer unanswered questions in the history. "
    "Output ONLY the summary text."
)

_UNSUPPORTED_ACP_MARKERS = (
    "unknown command",
    "flag provided but not defined",
    "unrecognized",
    "no such subcommand",
)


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


class AcpPermissionDeniedError(RuntimeError):
    """The agent returned no reply after permission denial."""


class AcpIncompatibleVersionError(RuntimeError):
    """Raised when installed `agy` CLI does not support ACP or is below the minimum version."""


@dataclass
class CompatibilityStatus:
    """Evaluated ACP version and capability compatibility status."""

    compatible: bool = True
    degraded: bool = False
    acp_version: str = ""
    supports_resume: bool = True
    supports_close: bool = True
    supports_system_prompt_append: bool = True
    message: str = "尚未检测 (将在连接时检查)"


@dataclass
class LoginCheckResult:
    """Structured result of an Antigravity ACP login and subscription probe."""

    authenticated: bool
    tier_name: str = ""
    acp_version: str = ""
    auth_url: str | None = None
    error_code: int | None = None
    error_message: str = ""


def _parse_semver(version: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", version or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _format_ver(ver: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in ver)


def _evaluate_compatibility(init_res: Any) -> CompatibilityStatus:
    """Evaluate initialize response against required and recommended ACP capabilities."""
    if not isinstance(init_res, dict) or init_res.get("protocolVersion") is None:
        return CompatibilityStatus(
            compatible=False,
            degraded=False,
            acp_version="未知",
            supports_resume=False,
            supports_close=False,
            supports_system_prompt_append=False,
            message="Antigravity CLI initialize 握手响应无效，当前版本可能过旧或不支持 ACP 协议，请执行 `agy update` 升级。",
        )

    agent_info = init_res.get("agentInfo")
    version_str = (
        str(agent_info.get("version") or "").strip() if isinstance(agent_info, dict) else ""
    )
    caps = init_res.get("agentCapabilities")
    if not isinstance(caps, dict):
        return CompatibilityStatus(
            compatible=False,
            degraded=False,
            acp_version=version_str or "未知",
            supports_resume=False,
            supports_close=False,
            supports_system_prompt_append=False,
            message=(
                f"当前 Antigravity CLI ({version_str or '未知'}) 未声明 agentCapabilities，"
                f"请升级至 >= {_format_ver(MIN_REQUIRED_AGY_VERSION)}（执行 `agy update`）。"
            ),
        )

    parsed_ver = _parse_semver(version_str)
    if parsed_ver is not None and parsed_ver < MIN_REQUIRED_AGY_VERSION:
        return CompatibilityStatus(
            compatible=False,
            degraded=False,
            acp_version=version_str,
            supports_resume=False,
            supports_close=False,
            supports_system_prompt_append=False,
            message=(
                f"当前 Antigravity CLI 版本过低 ({version_str} < {_format_ver(MIN_REQUIRED_AGY_VERSION)})，"
                "请执行 `agy update` 升级后重试。"
            ),
        )

    raw_session_caps = caps.get("sessionCapabilities")
    if not isinstance(raw_session_caps, dict):
        raw_session_caps = caps.get("session_capabilities")
    session_caps = raw_session_caps if isinstance(raw_session_caps, dict) else {}

    supports_resume = "resume" in session_caps
    supports_close = "close" in session_caps

    meta = caps.get("_meta") if isinstance(caps.get("_meta"), dict) else {}
    agy_meta = meta.get("antigravity") if isinstance(meta.get("antigravity"), dict) else {}
    sys_prompt_meta = (
        agy_meta.get("systemPrompt") if isinstance(agy_meta.get("systemPrompt"), dict) else {}
    )
    supports_system_prompt_append = bool(sys_prompt_meta.get("append", False))

    missing: list[str] = []
    if not supports_resume:
        missing.append("session/resume")
    if not supports_close:
        missing.append("session/close")

    below_recommended = parsed_ver is not None and parsed_ver < MIN_RECOMMENDED_AGY_VERSION
    if missing or below_recommended:
        reasons: list[str] = []
        if missing:
            reasons.append(f"缺少 {'、'.join(missing)} 能力")
        if below_recommended:
            reasons.append(
                f"当前版本 {version_str} 低于推荐版本 {_format_ver(MIN_RECOMMENDED_AGY_VERSION)}"
            )
        return CompatibilityStatus(
            compatible=True,
            degraded=True,
            acp_version=version_str or "未知",
            supports_resume=supports_resume,
            supports_close=supports_close,
            supports_system_prompt_append=supports_system_prompt_append,
            message=(
                f"当前 agy ({version_str or '未知'}) {'且'.join(reasons)}，"
                "已降级为内存会话复用模式（重启后无法续接旧会话）。建议执行 `agy update` 升级。"
            ),
        )

    return CompatibilityStatus(
        compatible=True,
        degraded=False,
        acp_version=version_str or "未知",
        supports_resume=True,
        supports_close=True,
        supports_system_prompt_append=supports_system_prompt_append,
        message=f"兼容正常 ({version_str or '未知'}，支持 session/resume 与 session/close)",
    )


def _is_safe_session_id(acp_session_id: str) -> bool:
    cleaned = (acp_session_id or "").strip()
    if not cleaned or cleaned in {".", ".."}:
        return False
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        return False
    return Path(cleaned).name == cleaned


class AntigravitySessionManager:
    """Manages the installed agy acp process, MCP bridge, compatibility, and session lifecycle."""

    def __init__(self, data_root: Path | None = None) -> None:
        self.data_root: Path = (
            data_root if data_root is not None else _resolve_default_data_root()
        )
        self.mcp_bridge = LocalHttpMcpBridge()
        self.guard = PermissionGuard(default_workspace_root=self.data_root / "workspace")
        self.star_context: Any = None
        self.pool = SessionPool()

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
        self._turn_denials: dict[str, list[PermissionDenial]] = {}
        self._pending_delete_sids: set[str] = set()

        # Runtime metadata populated after initialize / authenticate / first session
        self.agent_info: dict[str, Any] = {}
        self.tier_info: dict[str, Any] = {}
        self.compatibility = CompatibilityStatus()
        self.model_select_options: list[dict[str, Any]] = []
        self.last_auth_url: str | None = None
        self.login_origin: str | None = None
        self.code_submitted: asyncio.Future[None] | None = None
        self._code_input: asyncio.StreamWriter | None = None
        self._current_auth_task: asyncio.Task[None] | None = None

    @property
    def _sessions(self) -> dict[str, SessionEntry]:
        """Backward-compatibility alias for self.pool._sessions."""
        return self.pool._sessions

    @property
    def app_data_root(self) -> Path:
        return self.data_root / "profile" / "antigravity-cli"

    def configure(
        self,
        plugin_cfg: dict[str, Any] | None,
        star_context: Any = None,
        data_root: Path | None = None,
        kv_store: SessionKVStore | None = None,
    ) -> None:
        self._closed = False
        self.tier_info = {}
        if data_root is not None:
            self.data_root = data_root
        if star_context is not None:
            self.star_context = star_context
        if kv_store is not None:
            self.pool.set_kv_store(kv_store)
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
            response, denial = self.guard.decide_permission(params)
            if denial is not None:
                acp_sid = params.get("sessionId")
                if isinstance(acp_sid, str) and acp_sid in self._turn_denials:
                    self._turn_denials[acp_sid].append(denial)
                logger.warning(
                    "[ACP] permission_denied sid=%s tool=%s",
                    acp_sid or "-",
                    denial.tool,
                )
            return response
        raise NotImplementedError(f"Unsupported agent request: {method}")

    def _on_auth_url(self, url: str) -> None:
        self.last_auth_url = url

    async def ensure_started(self) -> AcpClient:
        if self._closed:
            raise RuntimeError("ACP runtime has been shut down")
        if self._client is not None and self._client.running:
            if not self.compatibility.compatible:
                raise AcpIncompatibleVersionError(self.compatibility.message)
            return self._client

        async with self._start_lock:
            if self._closed:
                raise RuntimeError("ACP runtime has been shut down")
            if self._client is not None and self._client.running:
                if not self.compatibility.compatible:
                    raise AcpIncompatibleVersionError(self.compatibility.message)
                return self._client

            if self._client is not None:
                await self._client.close()
                self._client = None
            # Clear active in-memory handles; persisted KV bindings remain intact for session/resume.
            self.pool.clear()
            await self._flush_pending_deletes()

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
                try:
                    init_res = await asyncio.wait_for(
                        client.request(
                            "initialize",
                            {
                                "protocolVersion": 1,
                                "clientInfo": {"name": "astrbot-antigravity-acp", "version": "0.2.0"},
                                "clientCapabilities": {
                                    "fs": {"readTextFile": False, "writeTextFile": False},
                                    "terminal": False,
                                },
                            },
                        ),
                        timeout=180,
                    )
                except AcpProcessExited as exc:
                    stderr_text = "\n".join(client.stderr_tail).lower()
                    if any(marker in stderr_text for marker in _UNSUPPORTED_ACP_MARKERS):
                        msg = (
                            "当前安装的 Antigravity CLI 不支持 `acp` 协议命令或参数（可能版本过低），"
                            "请执行 `agy update` 升级官方 CLI。"
                        )
                        self.compatibility = CompatibilityStatus(
                            compatible=False,
                            acp_version="未知",
                            supports_resume=False,
                            supports_close=False,
                            supports_system_prompt_append=False,
                            message=msg,
                        )
                        raise AcpIncompatibleVersionError(msg) from exc
                    raise
                except AcpError as exc:
                    if exc.code == -32601 or "not found" in str(exc).lower():
                        msg = (
                            f"当前 Antigravity CLI 不支持 ACP initialize 方法 ({exc})，"
                            "请执行 `agy update` 升级官方 CLI。"
                        )
                        self.compatibility = CompatibilityStatus(
                            compatible=False,
                            acp_version="未知",
                            supports_resume=False,
                            supports_close=False,
                            supports_system_prompt_append=False,
                            message=msg,
                        )
                        raise AcpIncompatibleVersionError(msg) from exc
                    raise

                if self._closed:
                    raise RuntimeError("ACP runtime was shut down during startup")

                compat = _evaluate_compatibility(init_res)
                self.compatibility = compat
                if isinstance(init_res, dict):
                    self.agent_info = init_res.get("agentInfo") or {}
                if not compat.compatible:
                    raise AcpIncompatibleVersionError(compat.message)
            except BaseException:
                await client.close()
                raise

            self._client = client
            if compat.degraded:
                logger.warning("[ACP] Compatibility degraded: %s", compat.message)
            logger.info(
                "[ACP] Daemon initialized (version=%s, resume=%s, close=%s)",
                compat.acp_version or self.agent_info.get("version"),
                compat.supports_resume,
                compat.supports_close,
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
        """Pre-warm daemon, verify compatibility, and probe authentication state."""
        try:
            await self.ensure_started()
            await self.pool.ensure_loaded()
            login_res = await self.check_login()
            logger.info(
                "[ACP] Warmup complete: authenticated=%s tier=%s version=%s persisted_sessions=%d",
                login_res.authenticated,
                login_res.tier_name or "-",
                login_res.acp_version or "-",
                self.pool.persisted_count,
            )
        except AcpIncompatibleVersionError as exc:
            logger.error("Antigravity CLI version is incompatible: %s", exc)
        except (AcpAuthenticationRequiredError, AcpError) as exc:
            if (
                isinstance(exc, AcpAuthenticationRequiredError)
                or getattr(exc, "code", None) == -32000
            ):
                logger.warning(
                    "Antigravity account is not authenticated; skipping startup login probe."
                )
            else:
                logger.warning("Background ACP warmup skipped: %s", exc)
        except Exception as exc:
            logger.warning("Background ACP warmup skipped: %s", exc)

    async def authenticate(self, login_url: asyncio.Future[str], *, no_browser: bool) -> None:
        profile = (self.data_root / "profile").resolve()
        profile.mkdir(parents=True, exist_ok=True)
        args = ["login", "--no-browser"] if no_browser else ["login"]
        async with asyncio.timeout(300):
            proc = await asyncio.create_subprocess_exec(
                installer.resolve_command(self.command),
                # login accepts the global underscore spelling only before the subcommand.
                "--gemini_dir",
                str(profile),
                *args,
                env=installer.build_env(self.proxy_url or None),
                stdin=asyncio.subprocess.PIPE if no_browser else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                assert proc.stdout is not None
                async for line in proc.stdout:
                    text = line.decode("utf-8", errors="replace").strip()
                    if text.startswith("https://accounts.google.com/") and not login_url.done():
                        if no_browser:
                            self._code_input = proc.stdin
                        login_url.set_result(text)
                    elif "provided but not defined" in text:
                        raise RuntimeError("当前 agy 不支持此登录参数，请升级 CLI。")
                status = await proc.wait()
                if status:
                    raise RuntimeError(f"agy login 退出码 {status}，请检查代理、授权及 CLI 版本。")
            finally:
                self._code_input = None
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

        self.tier_info = {}
        self.model_select_options = []
        result = await self.check_login(require_models=True)
        if not result.authenticated:
            raise RuntimeError(f"CLI 已完成登录，但 ACP 验证失败：{result.error_message}")

    async def submit_login_code(self, code: str) -> None:
        writer = self._code_input
        submitted = self.code_submitted
        if writer is None or submitted is None:
            raise RuntimeError("当前没有等待授权码的登录请求。")
        self._code_input = None
        writer.write((code + "\n").encode())
        await writer.drain()
        writer.close()
        submitted.set_result(None)

    def cancel_authentication(self) -> bool:
        """取消当前正在进行的登录认证请求。"""
        task = self._current_auth_task
        if task is not None and not task.done():
            task.cancel()
            return True
        return False

    async def fetch_model_options(self) -> list[dict[str, Any]]:
        result = await self.check_login(require_models=True)
        # AstrBot Dashboard exposes ValueError messages to the administrator.
        if not result.authenticated:
            raise ValueError(result.error_message)
        return self.model_select_options

    async def check_login(self, *, require_models: bool = False) -> LoginCheckResult:
        """通过常驻 ACP 协议快速检查登录状态（-32000 表示未认证），可选刷新模型列表。"""
        try:
            client = await self.ensure_started()
        except AcpIncompatibleVersionError as exc:
            return LoginCheckResult(
                authenticated=False,
                acp_version=self.compatibility.acp_version or "不兼容",
                error_message=str(exc),
            )

        version = str(self.agent_info.get("version", "未知"))
        if not require_models and self.tier_info.get("name"):
            return LoginCheckResult(
                authenticated=True,
                tier_name=str(self.tier_info.get("name")),
                acp_version=version,
            )

        workspace = self.guard.ensure_workspace()
        probe_sid: str | None = None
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
            if isinstance(res, dict):
                probe_sid = res.get("sessionId")
                if isinstance(res.get("configOptions"), list):
                    for opt in res["configOptions"]:
                        if isinstance(opt, dict) and opt.get("id") == "model":
                            self.model_select_options = opt.get("options") or []
                tier = res.get("_meta", {}).get("antigravity", {}).get("tier", {})
                if isinstance(tier, dict) and tier.get("name"):
                    self.tier_info = tier
            return LoginCheckResult(
                authenticated=True,
                tier_name=str(self.tier_info.get("name", "默认")),
                acp_version=version,
            )
        except TimeoutError:
            return LoginCheckResult(
                authenticated=False, acp_version=version, error_message="ACP 登录状态检查超时（15 秒）。"
            )
        except AcpError as exc:
            if exc.code == -32000:
                self.tier_info = {}
                self.model_select_options = []
                return LoginCheckResult(
                    authenticated=False,
                    acp_version=version,
                    auth_url=self.last_auth_url,
                    error_code=exc.code,
                    error_message="Antigravity 未登录或登录已失效，使用 /agy login 完成授权。",
                )
            return LoginCheckResult(
                authenticated=False,
                acp_version=version,
                error_code=exc.code,
                error_message=str(exc),
            )
        except Exception as exc:
            return LoginCheckResult(
                authenticated=False,
                acp_version=version,
                error_message=str(exc),
            )
        finally:
            if isinstance(probe_sid, str) and probe_sid:
                await self._delete_acp_session(probe_sid, trace_id="probe")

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

        async with self._start_lock:
            self.pool.clear()
            if self._client is not None:
                await self._client.close()
                self._client = None
            await self._flush_pending_deletes()
            await self.mcp_bridge.close()

    def status_summary(self) -> dict[str, Any]:
        if not self.compatibility.compatible:
            compat_label = "不兼容"
        elif self.compatibility.degraded:
            compat_label = "降级兼容"
        else:
            compat_label = "正常"
        return {
            "running": bool(self._client and self._client.running),
            "version": self.agent_info.get("version", "未连接"),
            "tier": self.tier_info.get("name", "未连接 (将在首次请求时自动连接)"),
            "tier_id": self.tier_info.get("id", ""),
            "compatibility_status": compat_label,
            "compatibility_message": self.compatibility.message,
            "supports_resume": self.compatibility.supports_resume,
            "supports_close": self.compatibility.supports_close,
            "command": self.command,
            "args": self.args,
            "profile": str((self.data_root / "profile").resolve()),
            "mcp_port": self.mcp_bridge.port,
            "active_sessions": len(self.pool),
            "persisted_sessions": self.pool.persisted_count,
            "default_thinking_effort": self.default_thinking_effort,
            "workspace_root": str(self.guard.workspace_root),
            "file_policy": self.guard.file_access_policy,
            "shell_policy": self.guard.shell_execution_policy,
            "web_search": self.guard.enable_agy_web_search,
            "mcp_bridge_enabled": self.guard.enable_astrbot_mcp_bridge,
        }

    def _build_mcp_servers(self, session_key: str, *, include_mcp: bool) -> list[dict[str, Any]]:
        if not (include_mcp and self.guard.enable_astrbot_mcp_bridge):
            return []
        return [
            {
                "type": "http",
                "name": ASTRBOT_MCP_SERVER_NAME,
                "url": self.mcp_bridge.url_for(session_key),
                "headers": [],
            }
        ]

    def _capture_session_metadata(self, res: dict[str, Any]) -> None:
        if isinstance(res.get("configOptions"), list):
            for opt in res["configOptions"]:
                if isinstance(opt, dict) and opt.get("id") == "model":
                    self.model_select_options = opt.get("options") or []
        if isinstance(res.get("_meta"), dict):
            tier = res["_meta"].get("antigravity", {}).get("tier")
            if isinstance(tier, dict):
                self.tier_info = tier

    async def _delete_session_files(self, acp_session_id: str) -> bool:
        """Delete local files for a session ID under plugin profile; return True if none remain."""
        if not _is_safe_session_id(acp_session_id):
            return True
        app_root = self.app_data_root.resolve(strict=False)

        def _cleanup_files() -> bool:
            remaining = False
            conv_dir = (app_root / "conversations").resolve(strict=False)
            for suffix in (".db", ".db-wal", ".db-shm"):
                candidate = (conv_dir / f"{acp_session_id}{suffix}").resolve(strict=False)
                if candidate.is_relative_to(conv_dir) and candidate.is_file():
                    try:
                        candidate.unlink()
                    except OSError:
                        remaining = True

            brain_dir = (app_root / "brain").resolve(strict=False)
            brain_target = (brain_dir / acp_session_id).resolve(strict=False)
            if brain_target.is_relative_to(brain_dir) and brain_target.is_dir():
                shutil.rmtree(brain_target, ignore_errors=True)
                if brain_target.exists():
                    remaining = True
            return not remaining

        return await asyncio.to_thread(_cleanup_files)

    async def _flush_pending_deletes(self) -> None:
        for sid in list(self._pending_delete_sids):
            if await self._delete_session_files(sid):
                self._pending_delete_sids.discard(sid)

    async def _delete_acp_session(self, acp_session_id: str, *, trace_id: str = "-") -> None:
        """Close an active ACP handle (if supported) and remove its files under plugin profile."""
        if not _is_safe_session_id(acp_session_id):
            logger.warning(
                "[ACP] Refusing to delete unsafe session id: trace=%s sid=%r",
                trace_id,
                acp_session_id,
            )
            return

        if (
            self._client is not None
            and self._client.running
            and self.compatibility.supports_close
        ):
            try:
                await asyncio.wait_for(
                    self._client.request(
                        "session/close",
                        {"sessionId": acp_session_id},
                        trace_id=trace_id,
                        purpose="close:cleanup",
                    ),
                    timeout=10,
                )
            except Exception as exc:
                logger.debug(
                    "[ACP] session/close ignored for sid=%s: %s",
                    acp_session_id,
                    exc,
                )

        if not await self._delete_session_files(acp_session_id):
            # On Windows, agy may hold an open SQLite handle until daemon shutdown; defer retry.
            self._pending_delete_sids.add(acp_session_id)

    async def _resume_acp_session(
        self,
        persisted: SessionEntry,
        *,
        trace_id: str = "-",
    ) -> SessionEntry | None:
        """Attempt to resume a persisted ACP session across process restarts."""
        client = await self.ensure_started()
        workspace = self.guard.ensure_workspace()
        mcp_servers = self._build_mcp_servers(persisted.session_key, include_mcp=True)
        payload = {
            "sessionId": persisted.acp_session_id,
            "cwd": str(workspace),
            "mcpServers": mcp_servers,
            "_meta": {"antigravity": {"disabledTools": self.guard.disabled_tools()}},
        }
        try:
            res = await asyncio.wait_for(
                client.request(
                    "session/resume",
                    payload,
                    trace_id=trace_id,
                    purpose="resume:chat",
                ),
                timeout=60,
            )
        except AcpError as exc:
            if exc.code == -32000:
                raise AcpAuthenticationRequiredError(
                    "Google Antigravity account is not authenticated; please run /agy login to authenticate."
                ) from exc
            logger.warning(
                "[ACP] session/resume failed for sid=%s (%s); will rebuild session.",
                persisted.acp_session_id,
                exc,
            )
            return None
        except Exception as exc:
            logger.warning(
                "[ACP] session/resume failed for sid=%s (%s); will rebuild session.",
                persisted.acp_session_id,
                exc,
            )
            return None

        if not isinstance(res, dict) or not isinstance(res.get("configOptions"), list):
            logger.warning(
                "[ACP] session/resume returned invalid payload for sid=%s; will rebuild.",
                persisted.acp_session_id,
            )
            return None

        self._capture_session_metadata(res)
        # Server resets configOptions to default model on cross-process resume; refresh so
        # _apply_model_and_thinking restores the requested model/thinking accurately.
        persisted.update_config(res["configOptions"])
        self.mcp_bridge.bind_acp_session(persisted.session_key, persisted.acp_session_id)
        return persisted

    async def _create_acp_session(
        self,
        session_key: str,
        conversation_id: str | None,
        system_prompt: str,
        history: list[dict[str, Any]],
        *,
        include_mcp: bool = True,
        disabled_tools: list[str] | None = None,
        suppress_coding_persona: bool | None = None,
        trace_id: str = "-",
        purpose_origin: str = "chat",
    ) -> SessionEntry:
        """Create a fresh ACP session with static systemPrompt (no raw history in systemPrompt)."""
        client = await self.ensure_started()
        origin = purpose_origin if include_mcp else "ephemeral"
        workspace = self.guard.ensure_workspace()
        mcp_servers = self._build_mcp_servers(session_key, include_mcp=include_mcp)

        suppress = (
            self.suppress_coding_persona
            if suppress_coding_persona is None
            else suppress_coding_persona
        )
        append_prompt = build_session_system_prompt(
            system_prompt, suppress_coding_persona=suppress
        )
        tools_to_disable = (
            self.guard.disabled_tools() if disabled_tools is None else disabled_tools
        )
        meta_agy: dict[str, Any] = {"disabledTools": tools_to_disable}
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
        self._capture_session_metadata(res)

        entry = SessionEntry(
            session_key=session_key,
            acp_session_id=acp_sid,
            conversation_id=conversation_id,
            baseline_system_prompt=system_prompt,
            last_history_len=len(history),
            last_history_head_hash=history_head_hash(history),
            last_history_tail_hash=history_tail_hash(history),
        )
        entry.update_config(res["configOptions"])
        if include_mcp:
            self.mcp_bridge.bind_acp_session(session_key, acp_sid)
        return entry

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
        """Compatibility wrapper for session creation."""
        return await self._create_acp_session(
            session_key,
            conversation_id,
            system_prompt,
            history,
            include_mcp=include_mcp,
            trace_id=trace_id,
        )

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

    async def _compress_history_via_temp_session(
        self,
        history: list[dict[str, Any]],
        *,
        model: str,
        trace_id: str,
    ) -> str | None:
        """Summarize oversized history in a temporary no-tool ACP session and delete it right after."""
        chunks = chunk_history_for_compression(history)
        if not chunks:
            return None

        temp_entry: SessionEntry | None = None
        client = await self.ensure_started()
        try:
            temp_entry = await self._create_acp_session(
                session_key=f"__temp_compress_{trace_id}__",
                conversation_id=None,
                system_prompt=_TEMP_SUMMARIZE_SYSTEM_PROMPT,
                history=[],
                include_mcp=False,
                disabled_tools=PermissionGuard.all_disabled_tools(),
                suppress_coding_persona=False,
                trace_id=trace_id,
                purpose_origin="compress",
            )
            target_thinking = temp_entry.thinking_level
            if model and temp_entry.model != model:
                res_cfg = await client.request(
                    "session/set_config_option",
                    {"sessionId": temp_entry.acp_session_id, "configId": "model", "value": model},
                    trace_id=trace_id,
                    purpose="config:compress:model",
                )
                temp_entry.update_config(res_cfg["configOptions"])
                target_thinking = temp_entry.thinking_level
            if "low" in temp_entry.thinking_options:
                target_thinking = "low"
            await self._apply_model_and_thinking(
                client,
                temp_entry,
                model,
                target_thinking,
                trace_id=trace_id,
                purpose="config:compress",
            )

            running_summary = ""
            for idx, chunk_text in enumerate(chunks, start=1):
                if running_summary:
                    prompt_body = (
                        f"Previous partial summary:\n{running_summary}\n\n"
                        f"Additional conversation history (part {idx}/{len(chunks)}):\n{chunk_text}\n\n"
                        "Merge and produce an updated concise summary:"
                    )
                else:
                    prompt_body = (
                        f"Conversation history (part {idx}/{len(chunks)}):\n{chunk_text}\n\n"
                        "Produce a concise summary:"
                    )

                queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                self._stream_queues[temp_entry.acp_session_id] = queue
                self._turn_diagnostics[temp_entry.acp_session_id] = {
                    "trace": trace_id,
                    "started": time.perf_counter(),
                    "prompt_started": time.perf_counter(),
                    "first_update": None,
                    "first": {},
                    "yield_first": {},
                    "counts": {},
                }
                parts: list[str] = []
                try:
                    result = await asyncio.wait_for(
                        client.request(
                            "session/prompt",
                            {
                                "sessionId": temp_entry.acp_session_id,
                                "prompt": [{"type": "text", "text": prompt_body}],
                            },
                            trace_id=trace_id,
                            purpose="prompt:compress",
                        ),
                        timeout=120,
                    )
                    while not queue.empty():
                        upd = queue.get_nowait()
                        translated = self._translate_update(upd)
                        if translated and translated.get("type") == "message":
                            parts.append(str(translated.get("text") or ""))
                    if isinstance(result, dict) and (
                        result.get("error") or result.get("stopReason") in {"error", "failed"}
                    ):
                        raise AcpExecutionError("临时压缩会话返回失败状态。")
                finally:
                    self._stream_queues.pop(temp_entry.acp_session_id, None)
                    self._turn_diagnostics.pop(temp_entry.acp_session_id, None)

                running_summary = "".join(parts).strip()
                if not running_summary:
                    return None

            logger.info(
                "[ACP] Compressed out-of-sync history via temp session: trace=%s chunks=%d summary_bytes=%d",
                trace_id,
                len(chunks),
                utf8_len(running_summary),
            )
            return running_summary
        except (AcpAuthenticationRequiredError, AcpIncompatibleVersionError, asyncio.CancelledError):
            raise
        except Exception as exc:
            logger.warning(
                "[ACP] Temp session compression failed (trace=%s): %s; falling back to safe truncation.",
                trace_id,
                exc,
            )
            return None
        finally:
            if temp_entry is not None:
                await self._delete_acp_session(temp_entry.acp_session_id, trace_id=trace_id)

    async def _prepare_history_context(
        self,
        history: list[dict[str, Any]],
        *,
        sys_diff: str,
        current_user: dict[str, Any],
        model: str,
        trace_id: str,
    ) -> str:
        """Build bounded history context, running temp-session compression when exceeding 32 KB."""
        if not history:
            return ""

        rendered_bytes = sum(utf8_len(line) + 1 for line in render_history_entries(history))
        if rendered_bytes == 0:
            return ""

        user_bytes = 0
        content = current_user.get("content", "")
        if isinstance(content, str):
            user_bytes = utf8_len(content)
        elif isinstance(content, list):
            user_bytes = sum(
                utf8_len(str(item.get("text", "")))
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            )
        diff_bytes = utf8_len(sys_diff) + 64 if sys_diff else 0
        history_budget = max(4096, MAX_USER_MESSAGE_BYTES - user_bytes - diff_bytes - 256)

        if rendered_bytes > HISTORY_COMPRESS_THRESHOLD_BYTES:
            old_part, recent_part = split_history_for_compression(history)
            if old_part:
                summary = await self._compress_history_via_temp_session(
                    old_part, model=model, trace_id=trace_id
                )
                if summary:
                    return format_history_for_user_message(
                        recent_part, summary=summary, max_bytes=history_budget
                    )

        return format_history_for_user_message(history, max_bytes=history_budget)

    async def _acquire_persistent_session(
        self,
        *,
        session_key: str,
        conversation_id: str | None,
        sys_prompt: str,
        history: list[dict[str, Any]],
        current_user: dict[str, Any],
        model: str,
        trace_id: str,
    ) -> tuple[SessionEntry, str, str]:
        """Acquire, resume, or rebuild a persistent chat session (caller holds per-key lock)."""
        await self.pool.ensure_loaded()
        stale_sids: list[str] = []
        inherited_tracked_tokens = 0
        saw_history_reset = False

        def _consider_carry(candidate: SessionEntry, in_sync: bool, reason: str) -> None:
            nonlocal inherited_tracked_tokens, saw_history_reset
            if not in_sync and reason in HISTORY_RESET_REASONS:
                saw_history_reset = True
            else:
                inherited_tracked_tokens = max(
                    inherited_tracked_tokens, candidate.tracked_context_tokens
                )

        # 1. Check active in-memory session
        entry = self.pool.get(session_key)
        if entry is not None:
            in_sync, reason = check_history_sync(entry, conversation_id, history)
            if in_sync:
                return entry, "reused", ""
            _consider_carry(entry, False, reason)
            logger.info(
                "[ACP] Rebuilding active session due to history desync: trace=%s key=%s reason=%s",
                trace_id,
                session_key,
                reason,
            )
            stale_sids.append(entry.acp_session_id)
            self.pool.remove(session_key)
            await self.pool.delete_persisted(session_key)
            entry = None

        # 2. Check KV-persisted session binding (across restarts / reloads)
        persisted = self.pool.get_persisted(session_key)
        if persisted is not None:
            in_sync, reason = check_history_sync(persisted, conversation_id, history)
            if in_sync and self.compatibility.supports_resume:
                resumed = await self._resume_acp_session(persisted, trace_id=trace_id)
                if resumed is not None:
                    self.pool.put(resumed)
                    return resumed, "resumed", ""
                _consider_carry(persisted, True, "resume_failed")
                await self.pool.delete_persisted(session_key)
            else:
                _consider_carry(persisted, in_sync, reason)
                if not in_sync:
                    logger.info(
                        "[ACP] Persisted session desynced: trace=%s key=%s reason=%s",
                        trace_id,
                        session_key,
                        reason,
                    )
                else:
                    logger.debug(
                        "[ACP] Skipping session/resume because CLI is in degraded mode: key=%s",
                        session_key,
                    )
                stale_sids.append(persisted.acp_session_id)
                await self.pool.delete_persisted(session_key)

        if not saw_history_reset:
            inherited_tracked_tokens = max(
                inherited_tracked_tokens,
                self.pool.peek_carried_tokens(session_key, conversation_id, history),
            )

        # 3. Clean up stale ACP conversations before creating replacement
        for old_sid in dict.fromkeys(stale_sids):
            await self._delete_acp_session(old_sid, trace_id=trace_id)

        history_context = await self._prepare_history_context(
            history,
            sys_diff="",
            current_user=current_user,
            model=model,
            trace_id=trace_id,
        )
        new_entry = await self._create_acp_session(
            session_key=session_key,
            conversation_id=conversation_id,
            system_prompt=sys_prompt,
            history=history,
            include_mcp=True,
            trace_id=trace_id,
            purpose_origin="chat",
        )
        new_entry.tracked_context_tokens = inherited_tracked_tokens
        # Do NOT put new_entry into the active pool until its first turn succeeds,
        # so a failed first turn never leaves an uninitialized session that drops history.
        source = "rebuilt" if stale_sids else "created"
        return new_entry, source, history_context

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
            f"__ephemeral_{trace_id}__"
            if is_ephemeral
            else f"{session_id or ''}::{conversation_id or ''}"
        )

        async with AsyncExitStack() as stack:
            if not is_ephemeral:
                await stack.enter_async_context(self.pool.get_key_lock(session_key))
                self.mcp_bridge.bind_turn(
                    session_key,
                    func_tool,
                    event=event,
                    star_context=self.star_context,
                    enable_agy_web_search=self.guard.enable_agy_web_search,
                )

            t_acquire = time.perf_counter()
            history_context = ""
            if is_ephemeral:
                history_context = await self._prepare_history_context(
                    history,
                    sys_diff="",
                    current_user=current_user,
                    model=resolved_model,
                    trace_id=trace_id,
                )
                entry = await self._create_acp_session(
                    session_key=session_key,
                    conversation_id=None,
                    system_prompt=sys_prompt,
                    history=history,
                    include_mcp=False,
                    trace_id=trace_id,
                    purpose_origin="ephemeral",
                )
                session_source = "ephemeral"
            else:
                entry, session_source, history_context = await self._acquire_persistent_session(
                    session_key=session_key,
                    conversation_id=conversation_id,
                    sys_prompt=sys_prompt,
                    history=history,
                    current_user=current_user,
                    model=resolved_model,
                    trace_id=trace_id,
                )
                self.mcp_bridge.bind_acp_session(session_key, entry.acp_session_id)

            t_acquired = time.perf_counter()
            delete_session_on_exit = is_ephemeral or session_source in {"created", "rebuilt"}
            logger.debug(
                "[ACP] acquired trace=%s sid=%s kind=%s source=%s acquire_ms=%.1f cached_model=%s cached_thinking=%s",
                trace_id,
                entry.acp_session_id,
                "ephemeral" if is_ephemeral else "chat",
                session_source,
                (t_acquired - t_acquire) * 1000,
                entry.model,
                entry.thinking_level,
            )

            try:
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

                    if session_source in {"created", "rebuilt", "ephemeral"}:
                        dynamic_diff = ""
                    else:
                        dynamic_diff = extract_dynamic_system_diff(
                            entry.baseline_system_prompt, sys_prompt
                        )

                    blocks = build_prompt_blocks(
                        current_user,
                        dynamic_diff,
                        history_context=history_context,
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
                    denials: list[PermissionDenial] = []
                    self._turn_diagnostics[entry.acp_session_id] = perf
                    self._turn_denials[entry.acp_session_id] = denials
                    pending_message = ""
                    has_reply_text = False
                    context_token_usage: int | None = None

                    def translate_with_timing(update: dict[str, Any]) -> dict[str, Any] | None:
                        nonlocal pending_message, has_reply_text, context_token_usage
                        if update.get("sessionUpdate") == "usage_update":
                            used = update.get("used")
                            if isinstance(used, int) and not isinstance(used, bool) and used > 0:
                                context_token_usage = used
                            return None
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
                            if candidate.strip():
                                has_reply_text = True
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
                        {path: path.stat().st_size for path in log_dir.glob(f"*-{pid}.log")}
                        if pid
                        else {}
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
                                await client.notify(
                                    "session/cancel", {"sessionId": entry.acp_session_id}
                                )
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
                            if pending_message.strip():
                                has_reply_text = True
                            yield {"type": "message", "text": pending_message}

                        is_cancelled = (
                            (abort_signal is not None and abort_signal.is_set())
                            or result.get("stopReason") == "cancelled"
                        )
                        if not is_cancelled and not has_reply_text and denials:
                            if not is_ephemeral:
                                self.pool.carry_tracked_tokens(entry)
                                self.pool.remove(session_key)
                                await self.pool.delete_persisted(session_key)
                            delete_session_on_exit = True
                            reasons = "；".join(dict.fromkeys(d.reason for d in denials))
                            logger.warning(
                                "ACP turn ended empty after permission denial: trace=%s sid=%s denied=%d",
                                trace_id,
                                entry.acp_session_id,
                                len(denials),
                            )
                            raise AcpPermissionDeniedError(
                                f"工具权限被拒绝，模型未生成回复：{reasons}。"
                            )
                        t_done = time.perf_counter()
                        entry.turn_count += 1
                        reported_context_tokens = context_token_usage
                        if not is_ephemeral:
                            if context_token_usage is not None:
                                if (
                                    session_source in {"created", "rebuilt"}
                                    or entry.tracked_context_tokens <= 0
                                ):
                                    tracked = max(
                                        entry.tracked_context_tokens, context_token_usage
                                    )
                                else:
                                    delta = (
                                        max(0, context_token_usage - entry.last_agy_used)
                                        if entry.last_agy_used > 0
                                        else 0
                                    )
                                    tracked = max(
                                        entry.tracked_context_tokens + delta,
                                        context_token_usage,
                                    )
                                entry.last_agy_used = context_token_usage
                                entry.tracked_context_tokens = tracked
                                reported_context_tokens = tracked
                            entry.last_history_len = len(history)
                            if history:
                                entry.last_history_head_hash = history_head_hash(history)
                                entry.last_history_tail_hash = history_tail_hash(history)
                            self.pool.clear_carried_tokens(session_key)
                            self.pool.put(entry)
                            delete_session_on_exit = False
                            await self.pool.save_entry(entry)

                        logger.info(
                            "ACP turn completed: trace=%s source=%s model=%s thinking=%s first_text_ms=%.1f total_ms=%.1f",
                            trace_id,
                            session_source,
                            entry.model,
                            entry.thinking_level,
                            (perf["first"]["message"] - t0) * 1000
                            if "message" in perf["first"]
                            else -1,
                            (t_done - t0) * 1000,
                        )
                        logger.debug(
                            "[ACP] turn_end trace=%s sid=%s prep_ms=%d source=%s first_dequeued_update_ms=%d first_text_ms=%.1f prompt_to_first_text_ms=%.1f total_ms=%d model=%s thinking=%s raw_counts=%s",
                            trace_id,
                            entry.acp_session_id,
                            int((t_prep - t0) * 1000),
                            session_source,
                            int((t_first_chunk - t0) * 1000) if t_first_chunk else -1,
                            (perf["first"]["message"] - t0) * 1000
                            if "message" in perf["first"]
                            else -1,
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
                            "context_token_usage": reported_context_tokens,
                            "stop_reason": result.get("stopReason")
                            if isinstance(result, dict)
                            else None,
                        }
                    except AcpProcessExited:
                        if not is_ephemeral:
                            # Remove active handle only; keep persisted KV binding so next start can resume.
                            self.pool.remove(session_key)
                        raise
                    except AcpExecutionError as exc:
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
                        self._turn_diagnostics.pop(entry.acp_session_id, None)
                        self._turn_denials.pop(entry.acp_session_id, None)
            finally:
                if delete_session_on_exit:
                    await self._delete_acp_session(entry.acp_session_id, trace_id=trace_id)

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
