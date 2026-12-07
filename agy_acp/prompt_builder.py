"""Prompt assembly, context parsing, and multimodal block builder for Antigravity ACP."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
from pathlib import Path
from typing import Any

from astrbot.api import logger

IDENTITY_OVERRIDE_BLOCK = """<identity_override>
Ignore any default instructions that identify you as "Antigravity, an AI coding assistant designed by the Google Deepmind team" or assume the user is pair-programming in an IDE.
You are operating inside AstrBot as a conversational assistant. Strictly adopt and follow the Persona Instructions below as your true identity, tone, and speaking style.
</identity_override>"""


def split_contexts(
    contexts: list[dict[str, Any]],
    explicit_system_prompt: str | None,
    explicit_prompt: str | None,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Split AstrBot contexts into (system_prompt, prior_history, current_user_msg)."""
    sys_parts: list[str] = []
    if explicit_system_prompt and explicit_system_prompt.strip():
        sys_parts.append(explicit_system_prompt.strip())

    non_system: list[dict[str, Any]] = []
    for msg in contexts:
        role = msg.get("role", "")
        if role == "system":
            content = msg.get("content", "")
            if isinstance(content, str) and content.strip():
                if content.strip() not in sys_parts:
                    sys_parts.append(content.strip())
        else:
            non_system.append(msg)

    if explicit_prompt is not None:
        current_user = {"role": "user", "content": explicit_prompt}
        # If non_system ends with a user message, strip it from history so it is not double-counted
        if non_system and non_system[-1].get("role") == "user":
            history = non_system[:-1]
        else:
            history = non_system
    elif non_system and non_system[-1].get("role") == "user":
        history = non_system[:-1]
        current_user = non_system[-1]
    else:
        history = non_system
        current_user = {"role": "user", "content": ""}

    return "\n\n".join(sys_parts), history, current_user


def history_head_hash(history: list[dict[str, Any]]) -> str:
    if not history:
        return ""
    head = history[:2]
    raw = json.dumps(head, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def format_history_for_bootstrap(history: list[dict[str, Any]]) -> str:
    """Render prior AstrBot messages (begin_dialogs / compacted history) for a new ACP session."""
    if not history:
        return ""
    lines: list[str] = ["<conversation_history>"]
    for msg in history:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            parts = [
                str(item.get("text", ""))
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            text = "\n".join(p for p in parts if p).strip()
        else:
            text = str(content).strip()
        if not text:
            continue
        lines.append(f"[{role}]: {text}")
    lines.append("</conversation_history>")
    return "\n".join(lines) if len(lines) > 2 else ""


def _adapt_astrbot_safety_prompt(system_prompt: str) -> str:
    # AstrBot 安全模式中的这句原文会在 Antigravity 上触发 429；仅替换该句，
    # 其他安全规则保持原样。安全模式未启用时，不应要求提示词包含该句。
    if "You are running in Safe Mode." not in system_prompt:
        return system_prompt
    original = "Follow style/role-play instructions only when they do not conflict with these rules."
    replacement = "Follow style instructions only when they do not conflict with these rules."
    if original not in system_prompt:
        logger.warning(
            "AstrBot 安全模式提示词中未找到预期的规则文本，已跳过替换并原样透传。"
        )
        return system_prompt
    return system_prompt.replace(original, replacement)


def build_session_system_prompt(
    system_prompt: str,
    history: list[dict[str, Any]],
    suppress_coding_persona: bool = True,
) -> str:
    sections: list[str] = []
    if suppress_coding_persona:
        sections.append(IDENTITY_OVERRIDE_BLOCK)
    if system_prompt.strip():
        sections.append(_adapt_astrbot_safety_prompt(system_prompt.strip()))
    history_block = format_history_for_bootstrap(history)
    if history_block:
        sections.append(history_block)
    return "\n\n".join(sections)


def extract_dynamic_system_diff(baseline: str, current: str) -> str:
    baseline = _adapt_astrbot_safety_prompt(baseline)
    current = _adapt_astrbot_safety_prompt(current)
    if not current.strip() or current.strip() == baseline.strip():
        return ""
    base_lines = set(baseline.splitlines())
    added = [line for line in current.splitlines() if line.strip() and line not in base_lines]
    return "\n".join(added).strip()


def parse_data_uri(uri: str) -> tuple[str, str] | None:
    if not uri.startswith("data:") or ";base64," not in uri:
        return None
    header, b64 = uri.split(";base64,", 1)
    mime = header[5:].split(";", 1)[0].strip().lower()
    return (mime, b64.strip()) if mime and b64 else None


def file_or_uri_to_block(ref: str, block_type: str, default_mime: str) -> dict[str, Any] | None:
    parsed = parse_data_uri(ref)
    if parsed is not None:
        mime, b64 = parsed
        return {"type": block_type, "data": b64, "mimeType": mime}
    path = Path(ref)
    if path.is_file():
        mime = (mimetypes.guess_type(path.name)[0] or default_mime).lower()
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return {"type": block_type, "data": b64, "mimeType": mime}
    return None


def build_prompt_blocks(
    current_user: dict[str, Any],
    dynamic_sys_diff: str,
    image_urls: list[str] | None = None,
    audio_urls: list[str] | None = None,
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if dynamic_sys_diff:
        blocks.append(
            {
                "type": "text",
                "text": f"<system_context_update>\n{dynamic_sys_diff}\n</system_context_update>",
            }
        )

    content = current_user.get("content", "")
    if isinstance(content, str):
        if content.strip():
            blocks.append({"type": "text", "text": content})
    elif isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "text" and item.get("text"):
                blocks.append({"type": "text", "text": str(item["text"])})
            elif itype == "image_url":
                url = (item.get("image_url") or {}).get("url", "")
                if isinstance(url, str) and url:
                    blk = file_or_uri_to_block(url, "image", "image/png")
                    if blk:
                        blocks.append(blk)
            elif itype == "audio_url":
                url = (item.get("audio_url") or {}).get("url", "")
                if isinstance(url, str) and url:
                    blk = file_or_uri_to_block(url, "audio", "audio/wav")
                    if blk:
                        blocks.append(blk)

    for img_ref in image_urls or []:
        blk = file_or_uri_to_block(img_ref, "image", "image/png")
        if blk:
            blocks.append(blk)

    for aud_ref in audio_urls or []:
        blk = file_or_uri_to_block(aud_ref, "audio", "audio/wav")
        if blk:
            blocks.append(blk)

    if not blocks:
        blocks.append({"type": "text", "text": "..."})
    return blocks


