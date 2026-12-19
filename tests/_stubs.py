"""Shared minimal AstrBot stubs and logger capture helpers for offline unit tests."""

from __future__ import annotations

import io
import sys
import types
from typing import Any


class CaptureLogger:
    def __init__(self) -> None:
        self.buffer = io.StringIO()

    def _write(self, msg: object, *args: object, **kwargs: object) -> None:
        text = str(msg) % args if args else str(msg)
        self.buffer.write(text + "\n")

    debug = info = warning = error = exception = _write


def ensure_astrbot_api() -> types.ModuleType:
    """Install minimal `astrbot` / `astrbot.api` stubs without clobbering existing modules."""
    if "astrbot" not in sys.modules:
        sys.modules["astrbot"] = types.ModuleType("astrbot")
    api = sys.modules.get("astrbot.api")
    if api is None:
        api = types.ModuleType("astrbot.api")
        api.logger = CaptureLogger()
        sys.modules["astrbot.api"] = api
    return api


def build_provider_stubs(logger_obj: Any) -> dict[str, types.ModuleType]:
    """Minimal AstrBot module stubs needed to import and test `provider.AntigravityACPProvider`."""

    class ProviderBase:
        def __init__(self, provider_config: dict, provider_settings: dict) -> None:
            self.provider_config = provider_config

        def set_model(self, model: str) -> None:
            self.model = model

        def get_model(self) -> str:
            return self.model

        def _ensure_message_to_dicts(self, contexts: Any) -> list:
            return contexts or []

    class Response(types.SimpleNamespace):
        def __init__(self, **kwargs: Any) -> None:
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

    def identity(*args: Any, **kwargs: Any) -> Any:
        return lambda value: value

    specs: dict[str, dict[str, Any]] = {
        "astrbot.api": {"logger": logger_obj, "ToolSet": object},
        "astrbot.api.provider": {
            "LLMResponse": Response,
            "Provider": ProviderBase,
            "ProviderType": types.SimpleNamespace(CHAT_COMPLETION="chat_completion"),
        },
        "astrbot.core.agent.message": {"ContentPart": object, "Message": object},
        "astrbot.core.platform.astr_message_event": {
            "current_message_event": types.SimpleNamespace(get=lambda: None)
        },
        "astrbot.core.provider.entities": {"TokenUsage": object, "ToolCallsResult": object},
        "astrbot.core.provider.register": {
            "provider_cls_map": {},
            "provider_registry": [],
            "register_provider_adapter": identity,
        },
    }
    stubs: dict[str, types.ModuleType] = {}
    for name, attrs in specs.items():
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        stubs[name] = mod
    return stubs
