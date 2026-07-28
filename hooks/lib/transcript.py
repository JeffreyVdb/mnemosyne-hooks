"""Transcript parsing, delta selection, and compact serialization."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

from .common import debug_log


_MEMORY_BLOCK = re.compile(
    r"<mnemosyne-memories\b[^>]*>.*</mnemosyne-memories\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_UNTERMINATED_MEMORY_BLOCK = re.compile(
    r"<mnemosyne-memories\b[^>]*>.*\Z",
    flags=re.IGNORECASE | re.DOTALL,
)


def strip_memory_blocks(text: str) -> str:
    """Remove injected blocks, failing closed on nested or smuggled close tags."""
    try:
        if not isinstance(text, str):
            return ""
        stripped = _MEMORY_BLOCK.sub("", text)
        return _UNTERMINATED_MEMORY_BLOCK.sub("", stripped)
    except Exception as exc:
        debug_log("strip_memory_blocks failed", error=exc)
        return ""


def parse_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """Parse valid JSON objects from a transcript JSONL file."""
    messages: list[dict[str, Any]] = []
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as transcript:
            for line in transcript:
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        messages.append(value)
                except (json.JSONDecodeError, TypeError):
                    continue
    except Exception as exc:
        debug_log("parse_jsonl failed", error=exc)
    return messages


def transcript_delta(
    messages: list[dict[str, Any]], checkpoint: int
) -> tuple[list[dict[str, Any]], int]:
    """Return messages after checkpoint and the new message-index checkpoint.

    Transcript shrinkage indicates compaction, so the delta restarts at zero.
    """
    try:
        index = max(0, int(checkpoint))
        if len(messages) < index:
            index = 0
        return messages[index:], len(messages)
    except Exception as exc:
        debug_log("transcript_delta failed", error=exc)
        return [], 0


def _record_role(record: dict[str, Any]) -> str:
    message = record.get("message")
    candidates = [
        record.get("role"),
        message.get("role") if isinstance(message, dict) else None,
        record.get("type"),
    ]
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        normalized = candidate.lower()
        if normalized in {"user", "human"} or "user" in normalized:
            return "user"
        if normalized == "assistant" or "assistant" in normalized:
            return "assistant"
        if normalized in {"tool", "tool_result", "function"} or "tool" in normalized:
            return "tool"
    return "event"


def _content_value(record: dict[str, Any]) -> Any:
    message = record.get("message")
    if isinstance(message, dict) and "content" in message:
        return message["content"]
    for key in ("content", "text", "output", "payload"):
        if key in record:
            return record[key]
    return ""


def _text_parts(value: Any, *, tool_limit: int, in_tool: bool = False) -> list[str]:
    if isinstance(value, str):
        clean = strip_memory_blocks(value).strip()
        if in_tool and len(clean) > tool_limit:
            clean = f"{clean[:tool_limit]}…"
        return [clean] if clean else []
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            parts.extend(_text_parts(item, tool_limit=tool_limit, in_tool=in_tool))
        return parts
    if isinstance(value, dict):
        item_type = str(value.get("type", "")).lower()
        if item_type in {"tool_use", "function_call"}:
            try:
                name = str(value.get("name", "unknown"))
                arguments = value.get("input", value.get("arguments", {}))
                encoded = json.dumps(arguments, ensure_ascii=False, default=str)
                if len(encoded) > tool_limit:
                    encoded = f"{encoded[:tool_limit]}…"
                return [f"[tool_use {name}: {encoded}]"]
            except Exception:
                return []
        is_tool = in_tool or item_type in {
            "tool_result",
            "tool_output",
            "function_result",
        }
        for key in ("text", "content", "output", "result"):
            if key in value:
                return _text_parts(value[key], tool_limit=tool_limit, in_tool=is_tool)
        if is_tool:
            try:
                encoded = json.dumps(value, ensure_ascii=False, default=str)
                return _text_parts(encoded, tool_limit=tool_limit, in_tool=True)
            except Exception:
                return []
    return []


def compact_serialize(
    messages: Iterable[dict[str, Any]],
    *,
    tool_result_max_chars: int = 1000,
    max_chars: int = 30_000,
) -> str:
    """Serialize role + text compactly, stripping injections and capping tools."""
    try:
        tool_limit = max(0, int(tool_result_max_chars))
        lines: list[str] = []
        for record in messages:
            if not isinstance(record, dict):
                continue
            role = _record_role(record)
            parts = _text_parts(
                _content_value(record),
                tool_limit=tool_limit,
                in_tool=role == "tool",
            )
            if not parts:
                continue
            text = "\n".join(parts)
            lines.append(f"{role}: {text}")

        serialized = "\n".join(lines)
        limit = max(0, int(max_chars))
        if len(serialized) <= limit:
            return serialized
        return f"{serialized[:limit]}…"
    except Exception as exc:
        debug_log("compact_serialize failed", error=exc)
        return ""
