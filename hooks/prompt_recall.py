#!/usr/bin/env python3
"""Gated per-prompt memory injection."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any, TextIO

try:
    from . import session_start
    from .lib import mnemo, state
    from .lib.common import debug_log, exit_zero, load_config, parse_hook_input
except ImportError:  # Direct execution after installation under scripts/.
    import session_start
    from lib import mnemo, state
    from lib.common import debug_log, exit_zero, load_config, parse_hook_input


HOOK_BUDGET_SECONDS = 9.0
PROMPT_HARD_MAX_CHARS = 800
QUERY_MAX_CHARS = 400
INJECT_TOP_K = 3
_SHELL_PROMPT = re.compile(r"^\s*(?:\$|>)\s+\S")


def _string_field(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    return value if isinstance(value, str) else ""


def _passes_gate(prompt: str, min_chars: int) -> bool:
    stripped = prompt.strip()
    return (
        len(stripped) >= max(0, int(min_chars))
        and not stripped.startswith("/")
        and not _SHELL_PROMPT.match(stripped)
    )


def _render_memories_with_ids(
    memories: list[dict[str, Any]],
    max_chars: int,
) -> tuple[str, list[str]]:
    if not memories:
        return "", []

    opening = "<mnemosyne-memories>\n"
    heading = "Relevant memories:\n"
    closing = (
        "\nUse /recall for deeper memory search.\n"
        "</mnemosyne-memories>"
    )
    try:
        limit = max(0, int(max_chars))
    except (TypeError, ValueError):
        return "", []
    available = limit - len(opening) - len(heading) - len(closing)
    if available < 3:
        return "", []

    lines: list[str] = []
    rendered_ids: list[str] = []
    for memory in memories:
        separator = 1 if lines else 0
        remaining = available - len("\n".join(lines)) - separator
        if remaining < 3:
            break
        content = session_start._neutralize_memory_tags(
            str(memory.get("content", ""))
        )
        line = f"- {content}"
        truncated = len(line) > remaining
        if truncated:
            line = line[: remaining - 1].rstrip() + "…"
        lines.append(line)
        memory_id = str(memory.get("id", ""))
        if memory_id:
            rendered_ids.append(memory_id)
        if truncated:
            break

    if not lines:
        return "", []
    return opening + heading + "\n".join(lines) + closing, rendered_ids


def _additional_context(block: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": block,
        }
    }


@exit_zero
def main(
    stream: TextIO | None = None,
    output: TextIO | None = None,
    *,
    state_dir: str | os.PathLike[str] | None = None,
) -> None:
    started = time.monotonic()
    config: dict[str, Any] | None = None
    try:
        payload = parse_hook_input(stream)
        config = load_config()
        prompt = _string_field(payload, "prompt")
        session_id = _string_field(payload, "session_id")
        if not _passes_gate(prompt, int(config["prompt_min_chars"])):
            return
        if not session_id:
            return

        remaining = max(0.0, started + HOOK_BUDGET_SECONDS - time.monotonic())
        try:
            recalled = mnemo.recall(
                prompt.strip()[:QUERY_MAX_CHARS],
                int(config["recall_top_k"]),
                timeout_seconds=float(config["mnemosyne_timeout_seconds"]),
                caller_budget_seconds=remaining,
            )
        except Exception as exc:
            debug_log(
                "UserPromptSubmit recall failed",
                error=exc,
                config=config,
            )
            return
        filtered = session_start.filter_memories(
            [recalled],
            float(config["prompt_score_floor"]),
        )[0]
        # An id-less result cannot participate in inject-once tracking, so it
        # is not an injectable Memory and must not consume a top-three/cap slot.
        memories = [
            memory
            for memory in filtered
            if str(memory.get("id", "")).strip()
        ][:INJECT_TOP_K]
        injected_ids = {
            str(memory_id)
            for memory_id in state.load_state(
                session_id,
                state_dir,
            ).get("injected_ids", [])
        }
        memories = [
            memory
            for memory in memories
            if str(memory.get("id", "")) not in injected_ids
        ]
        block, rendered_ids = _render_memories_with_ids(
            memories,
            min(PROMPT_HARD_MAX_CHARS, int(config["prompt_inject_max_chars"])),
        )
        if not block:
            return

        claimed_ids = state.claim_injected_ids(
            session_id,
            rendered_ids,
            state_dir,
        )
        if claimed_ids != set(rendered_ids):
            # A concurrent hook can only remove ids from this render result.
            # Filtering the original list preserves order, and an ordered
            # subset under the same cap cannot require more space.
            claimed_memories = [
                memory
                for memory in memories
                if str(memory.get("id", "")) in claimed_ids
            ]
            block, _rendered_ids = _render_memories_with_ids(
                claimed_memories,
                min(
                    PROMPT_HARD_MAX_CHARS,
                    int(config["prompt_inject_max_chars"]),
                ),
            )
        if block:
            try:
                destination = output or sys.stdout
                print(
                    json.dumps(
                        _additional_context(block),
                        separators=(",", ":"),
                    ),
                    file=destination,
                )
                destination.flush()
            except BaseException:
                state.release_injected_ids(
                    session_id,
                    claimed_ids,
                    state_dir,
                )
                raise
    finally:
        elapsed = max(0.0, time.monotonic() - started)
        debug_log(
            f"UserPromptSubmit total wall time: {elapsed:.3f}s",
            config=config,
        )


if __name__ == "__main__":
    raise SystemExit(main())
