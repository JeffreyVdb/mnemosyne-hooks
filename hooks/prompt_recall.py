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
    from .lib import mnemo, rerank, state
    from .lib.common import debug_log, exit_zero, load_config, parse_hook_input
    from .lib.project import project_name
except ImportError:  # Direct execution after installation under scripts/.
    import session_start
    from lib import mnemo, rerank, state
    from lib.common import debug_log, exit_zero, load_config, parse_hook_input
    from lib.project import project_name


HOOK_BUDGET_SECONDS = 9.0
PROMPT_HARD_MAX_CHARS = 2000
QUERY_MAX_CHARS = 400
INJECT_TOP_K = 5
RELATIVE_RELEVANCE_FLOOR = 0.80
_SHELL_PROMPT = re.compile(r"^\s*(?:\$|>)\s+\S")
_LEADING_PROJECT_TAG = re.compile(
    r"\s*\[project:\s*([^\]]+?)\]\s*",
    re.IGNORECASE,
)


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


def _visible_to_project(memory: dict[str, Any], current_project: str) -> bool:
    """Reject a Memory carrying a leading Project Tag for another project."""
    content = memory.get("content")
    if not isinstance(content, str):
        return True

    expected = " ".join(current_project.split()).casefold()
    offset = 0
    while match := _LEADING_PROJECT_TAG.match(content, offset):
        project = " ".join(match.group(1).split()).casefold()
        if not expected or project != expected:
            return False
        offset = match.end()
    return True


def render_memories(
    memories: list[dict[str, Any]],
    max_chars: int,
) -> str:
    if not memories:
        return ""

    opening = "<mnemosyne-memories>\n"
    heading = f"{session_start.MEMORY_PREAMBLE}\n"
    closing = (
        "\nUse /recall for deeper memory search.\n"
        "</mnemosyne-memories>"
    )
    try:
        limit = max(0, int(max_chars))
    except (TypeError, ValueError):
        return ""
    available = limit - len(opening) - len(heading) - len(closing)
    if available < 3:
        return ""

    lines: list[str] = []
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
        if truncated:
            break

    if not lines:
        return ""
    return opening + heading + "\n".join(lines) + closing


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

        session_state = state.load_state(session_id, state_dir)
        cwd = _string_field(payload, "cwd") or os.getcwd()
        current_project = (
            _string_field(session_state, "project") or project_name(cwd)
        )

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
        recalled = [
            memory
            for memory in recalled
            if _visible_to_project(memory, current_project)
        ]
        rerank_url = str(config["rerank_url"]).strip()
        reranked: list[dict[str, Any]] | None = None
        if rerank_url:
            candidates = session_start.filter_memories([recalled], -1.0)[0]
            remaining = max(
                0.0,
                started + HOOK_BUDGET_SECONDS - time.monotonic(),
            )
            if remaining >= 0.1:
                reranked = rerank.rank(
                    prompt.strip()[:QUERY_MAX_CHARS],
                    candidates,
                    url=rerank_url,
                    timeout_seconds=min(
                        float(config["rerank_timeout_seconds"]),
                        remaining,
                    ),
                )

        if reranked is not None:
            filtered = [
                memory
                for memory in reranked
                if float(memory.get("rerank_score", 0.0))
                >= float(config["rerank_score_floor"])
            ]
        else:
            filtered = session_start.filter_memories(
                [recalled],
                float(config["prompt_score_floor"]),
            )[0]
            if filtered:
                best_score = session_start._relevance_score(filtered[0])
                relative_floor = best_score * RELATIVE_RELEVANCE_FLOOR
                filtered = [
                    memory
                    for memory in filtered
                    if session_start._relevance_score(memory) >= relative_floor
                ]
        block = render_memories(
            filtered[:INJECT_TOP_K],
            min(PROMPT_HARD_MAX_CHARS, int(config["prompt_inject_max_chars"])),
        )
        if block:
            destination = output or sys.stdout
            print(
                json.dumps(
                    _additional_context(block),
                    separators=(",", ":"),
                ),
                file=destination,
            )
            destination.flush()
    finally:
        elapsed = max(0.0, time.monotonic() - started)
        debug_log(
            f"UserPromptSubmit total wall time: {elapsed:.3f}s",
            config=config,
        )


if __name__ == "__main__":
    raise SystemExit(main())
