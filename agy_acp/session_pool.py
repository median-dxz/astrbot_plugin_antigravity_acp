"""Session entry, standard KV persistence, and history sync tracking for Antigravity ACP."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Protocol

from .prompt_builder import history_head_hash, history_tail_hash

PERSIST_KEY = "acp_session_bindings_v1"

HISTORY_RESET_REASONS = frozenset(
    {
        "conversation_changed",
        "history_cleared",
        "history_shortened",
        "history_head_changed",
    }
)


class SessionKVStore(Protocol):
    """Minimal async KV persistence interface backed by AstrBot PluginKVStoreMixin."""

    async def get(self, key: str, default: Any = None) -> Any: ...

    async def put(self, key: str, value: Any) -> None: ...

    async def delete(self, key: str) -> None: ...


class _MemoryKVStore:
    """In-memory fallback KV store for standalone tests outside AstrBot Star."""

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    async def put(self, key: str, value: Any) -> None:
        self._data[key] = value

    async def delete(self, key: str) -> None:
        self._data.pop(key, None)


@dataclass
class SessionEntry:
    session_key: str
    acp_session_id: str
    conversation_id: str | None
    baseline_system_prompt: str
    last_history_len: int
    last_history_head_hash: str
    last_history_tail_hash: str = ""
    turn_count: int = 0
    last_agy_used: int = 0
    tracked_context_tokens: int = 0
    model: str = ""
    thinking_level: str = ""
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
            for option in config_options
            if option["id"] == self.thinking_config_id
            for choice in option.get("options", [])
        ]

    def to_record(self) -> dict[str, Any]:
        return {
            "session_key": self.session_key,
            "acp_session_id": self.acp_session_id,
            "conversation_id": self.conversation_id,
            "baseline_system_prompt": self.baseline_system_prompt,
            "last_history_len": self.last_history_len,
            "last_history_head_hash": self.last_history_head_hash,
            "last_history_tail_hash": self.last_history_tail_hash,
            "turn_count": self.turn_count,
            "last_agy_used": self.last_agy_used,
            "tracked_context_tokens": self.tracked_context_tokens,
            "model": self.model,
            "thinking_level": self.thinking_level,
            "thinking_config_id": self.thinking_config_id,
        }

    @classmethod
    def from_record(cls, session_key: str, data: dict[str, Any]) -> SessionEntry:
        return cls(
            session_key=str(data.get("session_key") or session_key),
            acp_session_id=str(data["acp_session_id"]),
            conversation_id=data.get("conversation_id"),
            baseline_system_prompt=str(data.get("baseline_system_prompt") or ""),
            last_history_len=int(data.get("last_history_len") or 0),
            last_history_head_hash=str(data.get("last_history_head_hash") or ""),
            last_history_tail_hash=str(data.get("last_history_tail_hash") or ""),
            turn_count=int(data.get("turn_count") or 0),
            last_agy_used=int(data.get("last_agy_used") or 0),
            tracked_context_tokens=int(data.get("tracked_context_tokens") or 0),
            model=str(data.get("model") or ""),
            thinking_level=str(data.get("thinking_level") or ""),
            thinking_config_id=str(data.get("thinking_config_id") or "thinking_level"),
        )


def check_history_sync(
    entry: SessionEntry | dict[str, Any],
    conversation_id: str | None,
    history: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Verify whether the AstrBot conversation history is still in sync with an ACP session."""
    if isinstance(entry, dict):
        entry_cid = entry.get("conversation_id")
        turn_count = int(entry.get("turn_count") or 0)
        last_len = int(entry.get("last_history_len") or 0)
        last_head = str(entry.get("last_history_head_hash") or "")
        last_tail = str(entry.get("last_history_tail_hash") or "")
    else:
        entry_cid = entry.conversation_id
        turn_count = entry.turn_count
        last_len = entry.last_history_len
        last_head = entry.last_history_head_hash
        last_tail = entry.last_history_tail_hash

    if entry_cid != conversation_id:
        return False, "conversation_changed"
    if not history and turn_count > 0:
        return False, "history_cleared"
    if len(history) < last_len:
        return False, "history_shortened"
    if last_head and history and history_head_hash(history) != last_head:
        return False, "history_head_changed"
    if (
        turn_count > 0
        and history
        and len(history) == last_len
        and last_tail
        and history_tail_hash(history) == last_tail
    ):
        return False, "history_reverted"
    return True, "ok"


class SessionPool:
    """Manages active ACP session mappings and persistent session bindings."""

    def __init__(self, kv_store: SessionKVStore | None = None) -> None:
        self._sessions: dict[str, SessionEntry] = {}
        self._persisted: dict[str, dict[str, Any]] = {}
        self._kv_store: SessionKVStore = kv_store if kv_store is not None else _MemoryKVStore()
        self._loaded = False
        self._load_lock = asyncio.Lock()
        self._persist_lock = asyncio.Lock()
        self._key_locks: dict[str, asyncio.Lock] = {}
        self._carried_tokens: dict[str, SessionEntry] = {}

    def set_kv_store(self, kv_store: SessionKVStore | None) -> None:
        if kv_store is not None and kv_store is not self._kv_store:
            self._kv_store = kv_store
            self._loaded = False
            self._persisted = {}

    def __len__(self) -> int:
        return len(self._sessions)

    @property
    def persisted_count(self) -> int:
        return len(self._persisted)

    def get_key_lock(self, session_key: str) -> asyncio.Lock:
        lock = self._key_locks.get(session_key)
        if lock is None:
            lock = asyncio.Lock()
            self._key_locks[session_key] = lock
        return lock

    def get(self, session_key: str) -> SessionEntry | None:
        return self._sessions.get(session_key)

    def put(self, entry: SessionEntry) -> None:
        self._sessions[entry.session_key] = entry

    def remove(self, session_key: str) -> SessionEntry | None:
        return self._sessions.pop(session_key, None)

    def clear(self) -> None:
        """Clear in-memory active handles (preserving persisted bindings for resume)."""
        self._sessions.clear()

    def carry_tracked_tokens(self, entry: SessionEntry) -> None:
        """Retain tracked tokens across non-reset eviction (e.g. permission denial)."""
        if entry.tracked_context_tokens > 0:
            self._carried_tokens[entry.session_key] = entry

    def peek_carried_tokens(
        self,
        session_key: str,
        conversation_id: str | None,
        history: list[dict[str, Any]],
    ) -> int:
        carried = self._carried_tokens.get(session_key)
        if carried is None:
            return 0
        in_sync, reason = check_history_sync(carried, conversation_id, history)
        return (
            carried.tracked_context_tokens
            if in_sync or reason not in HISTORY_RESET_REASONS
            else 0
        )

    def clear_carried_tokens(self, session_key: str) -> None:
        self._carried_tokens.pop(session_key, None)

    async def ensure_loaded(self) -> None:
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return
            raw = await self._kv_store.get(PERSIST_KEY, {})
            if isinstance(raw, dict):
                self._persisted = {
                    str(k): dict(v)
                    for k, v in raw.items()
                    if isinstance(v, dict) and v.get("acp_session_id")
                }
            else:
                self._persisted = {}
            self._loaded = True

    def get_persisted(self, session_key: str) -> SessionEntry | None:
        rec = self._persisted.get(session_key)
        if not isinstance(rec, dict) or not rec.get("acp_session_id"):
            return None
        return SessionEntry.from_record(session_key, rec)

    async def _flush_persisted(self) -> None:
        await self._kv_store.put(PERSIST_KEY, dict(self._persisted))

    async def save_entry(self, entry: SessionEntry) -> None:
        await self.ensure_loaded()
        async with self._persist_lock:
            self._persisted[entry.session_key] = entry.to_record()
            await self._flush_persisted()

    async def delete_persisted(self, session_key: str) -> dict[str, Any] | None:
        await self.ensure_loaded()
        async with self._persist_lock:
            removed = self._persisted.pop(session_key, None)
            if removed is not None:
                await self._flush_persisted()
            return removed
