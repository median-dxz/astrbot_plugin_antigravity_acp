"""AstrBot Provider adapter for Google Antigravity ACP (`antigravity_acp`)."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any, Literal

from astrbot.api import ToolSet, logger
from astrbot.api.provider import LLMResponse, Provider, ProviderType
from astrbot.core.agent.message import ContentPart, Message
from astrbot.core.platform.astr_message_event import current_message_event
from astrbot.core.provider.entities import (
    TokenUsage,
    ToolCallsResult,
)
from astrbot.core.provider.register import (
    provider_cls_map,
    provider_registry,
    register_provider_adapter,
)

from .agy_acp.session_manager import get_runtime_manager

PROVIDER_TYPE_NAME = "Antigravity ACP"
PROVIDER_DEFAULT_ID = "antigravity-acp"

DEFAULT_PROVIDER_CONFIG_TMPL: dict[str, Any] = {
    "id": PROVIDER_DEFAULT_ID,
    "type": PROVIDER_TYPE_NAME,
    "provider": "Google Antigravity ACP (Google AI Subscription)",
    "provider_type": "chat_completion",
    "enable": True,
    "model": "",
    "available_models": [],
    "modalities": ["text", "image", "audio", "tool_use"],
    "max_context_tokens": 1048576,
}


def unregister_antigravity_provider_adapter() -> None:
    """Idempotently remove existing adapter registration to prevent hot-reload ValueError."""
    provider_cls_map.pop(PROVIDER_TYPE_NAME, None)
    provider_registry[:] = [p for p in provider_registry if p.type != PROVIDER_TYPE_NAME]


unregister_antigravity_provider_adapter()


@register_provider_adapter(
    PROVIDER_TYPE_NAME,
    "Google Antigravity 个人订阅 ACP 适配器",
    provider_type=ProviderType.CHAT_COMPLETION,
    default_config_tmpl=DEFAULT_PROVIDER_CONFIG_TMPL,
    provider_display_name="Google Antigravity (ACP)",
)
class AntigravityACPProvider(Provider):
    """Custom AstrBot Chat Provider backed by persistent `agy_acp_server`."""

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)

        model = provider_config.get("model")

        if model:
            self.set_model(str(model))

    def get_current_key(self) -> str:
        return self._key

    def set_key(self, key: str) -> None:
        self._key = key

    async def get_models(self) -> list[str]:
        runtime_manager = get_runtime_manager()
        # Connect to ACP daemon if not yet ready so we discover dynamic models
        if runtime_manager._client is None or not runtime_manager._client.running:
            try:
                await runtime_manager.ensure_started()
            except Exception as exc:
                logger.debug("Daemon not ready during get_models discovery: %s", exc)

        # Model select options are populated upon session creation.
        # If not populated yet, run a lightweight login/session probe to capture dynamic models.
        if not runtime_manager.model_select_options:
            try:
                await runtime_manager.check_login(require_models=True)
            except Exception as exc:
                logger.debug("Model discovery probe during get_models failed: %s", exc)

        models: list[str] = []

        def _add_model(mid: Any) -> None:
            if not isinstance(mid, str):
                return
            cleaned = mid.strip()
            if not cleaned:
                return
            if cleaned not in models:
                models.append(cleaned)

        # 1. From ACP session config options (model select options)
        for opt in runtime_manager.model_select_options:
            if isinstance(opt, dict):
                _add_model(opt.get("value"))

        # 2. From user-configured available_models in provider instance (if any)
        for m in self.provider_config.get("available_models") or []:
            _add_model(m)

        return models

    @staticmethod
    def _build_token_usage(raw_usage: dict[str, Any] | None) -> TokenUsage | None:
        if not isinstance(raw_usage, dict):
            return None
        input_total = int(raw_usage.get("inputTokens") or 0)
        cached_read = int(raw_usage.get("cachedReadTokens") or 0)
        output_tokens = int(raw_usage.get("outputTokens") or 0)
        thought_tokens = int(raw_usage.get("thoughtTokens") or 0)
        return TokenUsage(
            input_other=max(0, input_total - cached_read),
            input_cached=cached_read,
            output=output_tokens + thought_tokens,
        )

    async def text_chat_stream(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: ToolSet | None = None,
        contexts: list[Message] | list[dict] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[LLMResponse, None]:
        started = time.perf_counter()
        runtime_manager = get_runtime_manager()
        trace_id = uuid.uuid4().hex[:8]
        emitted_kinds: set[str] = set()
        dict_contexts = self._ensure_message_to_dicts(contexts)
        effective_model = model or self.get_model()
        if not effective_model or not effective_model.strip():
            raise ValueError("AstrBot 未指定模型，请在提供商中选择模型")
        conversation_id: str | None = kwargs.get("conversation_id")
        abort_signal: asyncio.Event | None = kwargs.get("abort_signal")
        event = current_message_event.get()

        # Extract thinking/reasoning effort following: kwargs -> custom_extra_body -> None (fallback to plugin config)
        model_extra = self.provider_config.get("custom_extra_body") or {}
        call_extra = kwargs.get("custom_extra_body") or kwargs.get("extra_args") or {}
        override_thinking = (
            kwargs.get("reasoning_effort")
            or kwargs.get("thinking_effort")
            or kwargs.get("thinking_level")
            or kwargs.get("thinking")
            or call_extra.get("reasoning_effort")
            or call_extra.get("thinking_effort")
            or call_extra.get("thinking_level")
            or call_extra.get("thinking")
            or model_extra.get("reasoning_effort")
            or model_extra.get("thinking_effort")
            or model_extra.get("thinking_level")
            or model_extra.get("thinking")
        )

        full_text_parts: list[str] = []
        full_thought_parts: list[str] = []
        final_usage: TokenUsage | None = None

        try:
            async for chunk in runtime_manager.stream_turn(
                prompt=prompt,
                session_id=session_id,
                conversation_id=conversation_id,
                contexts=dict_contexts,
                system_prompt=system_prompt,
                func_tool=func_tool,
                image_urls=image_urls,
                audio_urls=audio_urls,
                model=effective_model,
                event=event,
                abort_signal=abort_signal,
                thinking_effort=override_thinking,
                trace_id=trace_id,
            ):
                ctype = chunk.get("type")
                if (
                    ctype in {"thought", "message"}
                    and chunk.get("text")
                    and ctype not in emitted_kinds
                ):
                    emitted_kinds.add(ctype)
                    logger.debug(
                        "[ACP] provider_first_%s trace=%s elapsed_ms=%.1f",
                        ctype,
                        trace_id,
                        (time.perf_counter() - started) * 1000,
                    )
                if ctype == "thought":
                    t_text = chunk.get("text", "")
                    if t_text:
                        full_thought_parts.append(t_text)
                        yield LLMResponse(
                            role="assistant",
                            reasoning_content=t_text,
                            is_chunk=True,
                        )
                elif ctype == "message":
                    m_text = chunk.get("text", "")
                    if m_text:
                        full_text_parts.append(m_text)
                        yield LLMResponse(
                            role="assistant",
                            completion_text=m_text,
                            is_chunk=True,
                        )
                elif ctype == "final":
                    final_usage = self._build_token_usage(chunk.get("usage"))
        except Exception as exc:
            exc_name = type(exc).__name__
            if exc_name == "AcpPermissionDeniedError":
                logger.warning("Chat turn ended empty due to permission denial: %s", exc)
                yield LLMResponse(
                    role="err",
                    completion_text=f"【Google Antigravity 权限提示】{exc}",
                    is_chunk=False,
                )
                return
            if exc_name == "AcpIncompatibleVersionError":
                logger.warning("Chat request rejected: incompatible Antigravity CLI version: %s", exc)
                yield LLMResponse(
                    role="err",
                    completion_text=f"【Google Antigravity 兼容性提示】{exc}",
                    is_chunk=False,
                )
                return
            is_unauth = (
                getattr(exc, "code", None) == -32000
                or exc_name == "AcpAuthenticationRequiredError"
                or "未登录" in str(exc)
            )
            if is_unauth:
                logger.warning("Chat request rejected: Antigravity account is not authenticated.")
                yield LLMResponse(
                    role="err",
                    completion_text="【Google Antigravity 提示】当前账号尚未完成登录认证或登录已失效，请联系管理员发送 /agy login 进行认证授权。",
                    is_chunk=False,
                )
                return
            logger.exception("AntigravityACPProvider stream_turn failed")
            yield LLMResponse(
                role="err",
                completion_text=f"Antigravity ACP error: {exc}",
                is_chunk=False,
            )
            return

        final_text = "".join(full_text_parts)
        final_thought = "".join(full_thought_parts) or None
        logger.debug(
            "[ACP] provider_final trace=%s elapsed_ms=%.1f text_chars=%d thought_chars=%d",
            trace_id,
            (time.perf_counter() - started) * 1000,
            len(final_text),
            len(final_thought or ""),
        )
        yield LLMResponse(
            role="assistant",
            completion_text=final_text,
            reasoning_content=final_thought,
            is_chunk=False,
            usage=final_usage,
        )

    async def text_chat(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: ToolSet | None = None,
        contexts: list[Message] | list[dict] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        final_resp: LLMResponse | None = None
        async for resp in self.text_chat_stream(
            prompt=prompt,
            session_id=session_id,
            image_urls=image_urls,
            audio_urls=audio_urls,
            func_tool=func_tool,
            contexts=contexts,
            system_prompt=system_prompt,
            tool_calls_result=tool_calls_result,
            model=model,
            tool_choice=tool_choice,
            request_max_retries=request_max_retries,
            extra_user_content_parts=extra_user_content_parts,
            **kwargs,
        ):
            if not resp.is_chunk:
                final_resp = resp
        if final_resp is None:
            return LLMResponse(role="err", completion_text="Antigravity ACP 未返回结果")
        return final_resp
