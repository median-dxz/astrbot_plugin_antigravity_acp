"""Session entry, lifecycle tracking, and pre-warmed session pool for Antigravity ACP."""

from __future__ import annotations

import asyncio
import itertools
from contextlib import suppress
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import logger

from .prompt_builder import history_head_hash


@dataclass
class SessionEntry:
    session_key: str
    acp_session_id: str
    conversation_id: str | None
    baseline_system_prompt: str
    last_history_len: int
    last_history_head_hash: str
    turn_count: int = 0
    model: str = ""
    thinking_level: str = ""
    is_prewarmed: bool = False
    mcp_session_key: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    thinking_config_id: str = "thinking_level"
    thinking_options: list[str] = field(default_factory=list)

    def update_config(self, config_options: list[dict[str, Any]]) -> None:
        values = {option["id"]: option["currentValue"] for option in config_options}
        self.model = values["model"]
        self.thinking_config_id = "thought_level" if "thought_level" in values else "thinking_level"
        self.thinking_level = values.get(self.thinking_config_id, "")
        self.thinking_options = [
            choice["value"]
            for option in config_options if option["id"] == self.thinking_config_id
            for choice in option.get("options", [])
        ]


class SessionPool:
    """Manages active ACP sessions and a background pre-warmed session pool."""

    def __init__(self, max_turns: int = 50, warm_target_size: int = 2) -> None:
        self.max_session_turns_before_compact = max(1, max_turns)
        self.warm_target_size = max(0, warm_target_size)
        self._sessions: dict[str, SessionEntry] = {}
        self._warm_pool: list[SessionEntry] = []
        self._pool_lock = asyncio.Lock()
        self._refill_lock = asyncio.Lock()
        self._refill_task: asyncio.Task[None] | None = None
        self._warm_ids = itertools.count()

    async def stop_refill(self) -> None:
        task = self._refill_task
        self._refill_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def _schedule_refill(
        self, create_fn: Callable[..., Coroutine[Any, Any, SessionEntry]]
    ) -> None:
        if len(self._warm_pool) >= self.warm_target_size:
            return
        if self._refill_task is None or self._refill_task.done():
            self._refill_task = asyncio.create_task(self.refill_pool(create_fn))
            self._refill_task.add_done_callback(self._refill_finished)

    @staticmethod
    def _refill_finished(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("ACP background refill failed", exc_info=(type(error), error, error.__traceback__))

    def __len__(self) -> int:
        return len(self._sessions)

    def get(self, session_key: str) -> SessionEntry | None:
        return self._sessions.get(session_key)

    def remove(self, session_key: str) -> SessionEntry | None:
        return self._sessions.pop(session_key, None)

    def clear(self) -> None:
        self._sessions.clear()
        self._warm_pool.clear()

    def should_rebuild_session(
        self,
        entry: SessionEntry,
        conversation_id: str | None,
        history: list[dict[str, Any]],
        *,
        is_ephemeral: bool = False,
    ) -> bool:
        if is_ephemeral:
            return entry.turn_count >= self.max_session_turns_before_compact
        if entry.conversation_id != conversation_id:
            return True
        if entry.turn_count >= self.max_session_turns_before_compact:
            return True
        # If user explicitly cleared conversation history (e.g. /clear), rebuild ACP session
        if not history and entry.turn_count > 0:
            return True
        return False

    async def acquire_session(
        self,
        session_key: str,
        conversation_id: str | None,
        system_prompt: str,
        history: list[dict[str, Any]],
        *,
        is_ephemeral: bool,
        create_fn: Callable[..., Coroutine[Any, Any, SessionEntry]],
    ) -> tuple[SessionEntry, str]:
        """Acquire a usable session.

        Returns (entry, source), where source is 'reused', 'prewarmed', or 'created'.
        """
        entry = self._sessions.get(session_key)
        if entry is not None and not self.should_rebuild_session(
            entry, conversation_id, history, is_ephemeral=is_ephemeral
        ):
            return entry, "reused"

        # Session needs creation or rebuild. Try pulling from the pre-warmed pool first!
        # Pre-warmed pool is reserved strictly for real user sessions, not ephemeral background tasks
        can_use_prewarmed = not is_ephemeral
        async with self._pool_lock:
            if can_use_prewarmed and self._warm_pool:
                prewarmed_entry = self._warm_pool.pop(0)
                prewarmed_entry.session_key = session_key
                prewarmed_entry.conversation_id = conversation_id
                prewarmed_entry.baseline_system_prompt = system_prompt
                prewarmed_entry.last_history_len = len(history)
                prewarmed_entry.last_history_head_hash = history_head_hash(history)
                prewarmed_entry.is_prewarmed = False
                self._sessions[session_key] = prewarmed_entry
                logger.debug(
                    "[Antigravity ACP] Acquired pre-warmed session: sid=%s, bound_to=%s (latency=0ms)",
                    prewarmed_entry.acp_session_id[:8],
                    session_key,
                )
                # Background replenish
                self._schedule_refill(create_fn)
                return prewarmed_entry, "prewarmed"

        # No compatible idle session is available; create on demand.
        logger.debug(
            "[Antigravity ACP] Pre-warmed pool missed or bypass (pool_size=%d, history_len=%d). Creating on-demand ACP session...",
            len(self._warm_pool),
            len(history),
        )
        new_entry = await create_fn(
            session_key=session_key,
            conversation_id=conversation_id,
            system_prompt=system_prompt,
            history=history,
            include_mcp=not is_ephemeral,
        )
        self._sessions[session_key] = new_entry
        # Background replenish
        self._schedule_refill(create_fn)
        return new_entry, "created"

    async def refill_pool(
        self,
        create_fn: Callable[..., Coroutine[Any, Any, SessionEntry]],
    ) -> None:
        """Asynchronously replenish the warm pool to target size."""
        if len(self._warm_pool) >= self.warm_target_size:
            return

        async with self._refill_lock:
            while len(self._warm_pool) < self.warm_target_size:
                logger.debug("Background pre-warming 1 idle ACP session...")
                pool_key = f"__prewarmed_idle_{id(self)}_{next(self._warm_ids)}__"
                idle_entry = await create_fn(
                    session_key=pool_key,
                    conversation_id=None,
                    system_prompt="",
                    history=[],
                    include_mcp=True,
                )
                idle_entry.is_prewarmed = True
                async with self._pool_lock:
                    self._warm_pool.append(idle_entry)
                logger.debug(
                    "Pre-warmed idle ACP session ready (sid=%s, warm_pool_size=%d)",
                    idle_entry.acp_session_id[:8],
                    len(self._warm_pool),
                )
