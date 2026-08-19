#!/usr/bin/env python3
"""Session Injection and best-effort recovery of abandoned sessions."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, TextIO

try:
    from .lib import mnemo, preferences, state, transcript
    from .lib.common import debug_log, exit_zero, load_config, parse_hook_input
    from .lib.project import project_name
except ImportError:  # Direct execution after installation under scripts/.
    from lib import mnemo, preferences, state, transcript
    from lib.common import debug_log, exit_zero, load_config, parse_hook_input
    from lib.project import project_name


HOOK_BUDGET_SECONDS = 14.0
SWEEP_BUDGET_SECONDS = 10.0
SESSION_HARD_MAX_CHARS = 2500
SESSION_PROJECT_MAX_ITEMS = 4
# Researched subject matter is stored on purpose — it is what makes a later
# prompt about that subject recall something — but it is not standing context.
SESSION_EXCLUDED_SOURCES = frozenset({"reference"})
MEMORY_PREAMBLE = (
    "Relevant memories from past conversations (prioritize recent when "
    "conflicting). Only use memories that are directly useful to continue "
    "this conversation; ignore the rest:"
)
STALE_STATE_AGE_SECONDS = 60.0 * 60.0
_MIN_CALL_BUDGET_SECONDS = 1.1
_NOISE_PREFIX = re.compile(
    r"^\s*(?:\[project:[^\]]+\]\s*)?"
    r"(?:\[(?:user|assistant)\]|<(?:think|analysis|reflection)>|\[memoria\b)",
    re.IGNORECASE,
)
_MEMORY_TAG = re.compile(
    r"</?mnemosyne-memories\b",
    re.IGNORECASE,
)
_CONTENT_TOKEN = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_NEAR_DUPLICATE_CONTAINMENT = 0.60
_NEAR_DUPLICATE_MIN_TOKENS = 8
Recall = Callable[..., list[dict[str, Any]]]
SweepExtractor = Callable[[dict[str, Any], float], bool]


def _string_field(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    return value if isinstance(value, str) else ""


def _future_sweep_extractor(
    session_state: dict[str, Any],
    caller_budget_seconds: float,
) -> bool:
    """Call ticket 0004's extraction seam when it is available.

    Ticket 0004 owns transcript parsing, LLM extraction, storage, deduplication,
    and checkpoint commits. Its seam returns True only when the stale state can
    safely be deleted.
    """
    try:
        try:
            from .lib.extract import extract_session_state
        except ImportError:
            from lib.extract import extract_session_state
    except ImportError:
        debug_log("Sweep deferred: extraction support is not installed")
        return False

    try:
        return bool(
            extract_session_state(
                session_state,
                caller_budget_seconds=caller_budget_seconds,
            )
        )
    except Exception as exc:
        debug_log("Sweep extraction failed", error=exc)
        return False


def sweep_stale_state(
    current_session_id: str,
    *,
    started_at: float,
    deadline: float,
    state_dir: str | os.PathLike[str] | None = None,
    extractor: SweepExtractor | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    stale_after_seconds: float = STALE_STATE_AGE_SECONDS,
) -> int:
    """Extract and delete inactive session states until the shared deadline.

    A state is deleted only after the extraction seam reports success. This
    intentionally retains abandoned state while ticket 0004 is unavailable.
    """
    using_default_extractor = extractor is None
    extracted = extractor or _future_sweep_extractor
    swept = 0
    candidates: list[tuple[float, Path, dict[str, Any]]] = []

    for path in state.list_state_files(state_dir):
        try:
            stale = state.load_state_file(path)
            if _string_field(stale, "session_id") == current_session_id:
                continue
            last_activity = path.stat().st_mtime
            transcript_path = _string_field(stale, "transcript_path")
            if transcript_path:
                try:
                    last_activity = max(
                        last_activity,
                        Path(transcript_path).stat().st_mtime,
                    )
                except OSError:
                    pass
            if started_at - last_activity >= max(0.0, stale_after_seconds):
                candidates.append((last_activity, path, stale))
        except OSError as exc:
            debug_log("Sweep could not inspect a state file", error=exc)

    for _modified, path, _discovered_state in sorted(
        candidates,
        key=lambda item: item[0],
    ):
        remaining = deadline - monotonic()
        if remaining < _MIN_CALL_BUDGET_SECONDS:
            break

        with state.claim_state_file(path) as claimed:
            if not claimed:
                continue

            stale = state.load_state_file(path)
            messages = transcript.parse_jsonl(
                _string_field(stale, "transcript_path")
            )
            delta, _new_checkpoint = transcript.transcript_delta(
                messages,
                stale.get("checkpoint", 0),
            )
            if not delta:
                if state.delete_state_file(path):
                    swept += 1
                continue

            remaining = deadline - monotonic()
            if remaining < _MIN_CALL_BUDGET_SECONDS:
                break
            try:
                extraction_state = stale
                if using_default_extractor:
                    extraction_state = {
                        **stale,
                        "_state_dir": str(path.parent),
                        "_preserve_state_mtime": True,
                    }
                succeeded = extracted(extraction_state, remaining)
            except Exception as exc:
                debug_log("Sweep extractor seam failed", error=exc)
                succeeded = False

            if succeeded and state.delete_state_file(path):
                swept += 1

    return swept


def _clean_content(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return _neutralize_memory_tags(" ".join(value.split()))


def _neutralize_memory_tags(value: str) -> str:
    """Render wrapper-like tags as text so recalled content cannot escape."""
    return _MEMORY_TAG.sub(
        lambda match: f"&lt;{match.group(0)[1:]}",
        value,
    )


def _relevance_score(memory: dict[str, Any]) -> float:
    """Prefer Mnemosyne's lexical relevance over its recency-decayed score."""
    for key in ("keyword_score", "score"):
        if key not in memory:
            continue
        try:
            score = float(memory[key])
        except (AttributeError, TypeError, ValueError):
            continue
        if math.isfinite(score):
            return score
    return 0.0


def _content_tokens(content: str) -> set[str]:
    tokens: set[str] = set()
    for raw_token in _CONTENT_TOKEN.findall(content):
        token = raw_token.casefold()
        if len(token) <= 2:
            continue
        if len(token) > 4 and token.endswith("s"):
            token = token[:-1]
        tokens.add(token)
    return tokens


def _is_near_duplicate(content: str, prior_contents: list[str]) -> bool:
    tokens = _content_tokens(content)
    if len(tokens) < _NEAR_DUPLICATE_MIN_TOKENS:
        return False
    for prior in prior_contents:
        prior_tokens = _content_tokens(prior)
        smaller = min(len(tokens), len(prior_tokens))
        if smaller < _NEAR_DUPLICATE_MIN_TOKENS:
            continue
        containment = len(tokens & prior_tokens) / smaller
        if containment >= _NEAR_DUPLICATE_CONTAINMENT:
            return True
    return False


def filter_memories(
    groups: list[list[dict[str, Any]]],
    score_floor: float,
    prior_contents: list[str] | None = None,
) -> list[list[dict[str, Any]]]:
    """Apply the Score Floor, transcript-noise filter, and cross-group dedup.

    ``prior_contents`` seeds the dedup state with content that is already going
    to be rendered — the enumerated Preferences — so a project Fact restating
    one of them is dropped.
    """
    seen_ids: set[str] = set()
    accepted_contents: list[str] = list(prior_contents or [])
    seen_content: set[str] = {
        content.casefold() for content in accepted_contents
    }
    filtered: list[list[dict[str, Any]]] = []

    for group in groups:
        survivors: list[dict[str, Any]] = []
        for memory in sorted(group, key=_relevance_score, reverse=True):
            score = _relevance_score(memory)
            content = _clean_content(memory.get("content"))
            memory_id = str(memory.get("id", ""))
            content_key = content.casefold()
            if (
                not math.isfinite(score)
                or score < score_floor
                or not content
                or _NOISE_PREFIX.match(content)
                or (memory_id and memory_id in seen_ids)
                or content_key in seen_content
                or _is_near_duplicate(content, accepted_contents)
            ):
                continue
            survivor = dict(memory)
            survivor.update(
                {"id": memory_id, "content": content, "score": score}
            )
            survivors.append(survivor)
            if memory_id:
                seen_ids.add(memory_id)
            seen_content.add(content_key)
            accepted_contents.append(content)
        filtered.append(survivors)

    return filtered


def render_memories(
    preferences: list[dict[str, Any]],
    project_facts: list[dict[str, Any]],
    project: str,
    max_chars: int,
) -> str:
    """Render a well-formed memory block without exceeding max_chars."""
    if not preferences and not project_facts:
        return ""

    opening = f"<mnemosyne-memories>\n{MEMORY_PREAMBLE}\n"
    closing = (
        "\nUse /recall for deeper memory search.\n"
        "</mnemosyne-memories>"
    )
    try:
        limit = max(0, int(max_chars))
    except (TypeError, ValueError):
        return ""
    available = limit - len(opening) - len(closing)
    if available <= 0:
        return ""

    body_lines: list[str] = []
    rendered_items = 0
    sections = [
        ("User preferences:", preferences),
        (f"Project '{project}':", project_facts),
    ]
    for header, items in sections:
        if not items:
            continue
        separator = 1 if body_lines else 0
        remaining = available - len("\n".join(body_lines))
        if remaining < separator + len(header) + 1 + 3:
            continue
        body_lines.append(header)

        for item in items:
            remaining = available - len("\n".join(body_lines)) - 1
            if remaining < 3:
                break
            content = _neutralize_memory_tags(str(item["content"]))
            line = f"- {content}"
            truncated = len(line) > remaining
            if truncated:
                line = line[: remaining - 1].rstrip() + "…"
            body_lines.append(line)
            rendered_items += 1
            if truncated:
                break

    if not rendered_items:
        return ""
    return opening + "\n".join(body_lines) + closing


def select_preferences(
    project: str,
    config: dict[str, Any],
    *,
    caller_budget_seconds: float,
) -> list[dict[str, Any]]:
    """Enumerate the global Preferences to inject; never raise."""
    return preferences.global_preferences(
        project,
        config,
        caller_budget_seconds=caller_budget_seconds,
    )


def _remaining(deadline: float, monotonic: Callable[[], float]) -> float:
    return max(0.0, deadline - monotonic())


def run_session_start(
    payload: dict[str, Any],
    *,
    state_dir: str | os.PathLike[str] | None = None,
    recall: Recall | None = None,
    extractor: SweepExtractor | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
) -> str:
    """Run SessionStart and return additional context, or an empty string."""
    started = monotonic()
    started_at = wall_clock()
    hook_deadline = started + HOOK_BUDGET_SECONDS
    sweep_deadline = min(started + SWEEP_BUDGET_SECONDS, hook_deadline)
    config = load_config()

    session_id = _string_field(payload, "session_id")
    transcript_path = _string_field(payload, "transcript_path")
    cwd = _string_field(payload, "cwd") or os.getcwd()
    current_project = project_name(cwd)

    if session_id:
        state.initialize_state(
            session_id,
            transcript_path,
            cwd=cwd,
            project=current_project,
            state_dir=state_dir,
        )
        sweep_stale_state(
            session_id,
            started_at=started_at,
            deadline=sweep_deadline,
            state_dir=state_dir,
            extractor=extractor,
            monotonic=monotonic,
        )

    recall_memory = recall or mnemo.recall
    top_k = int(config["recall_top_k"])
    project_query = f"[project: {current_project}] {current_project}"
    recalled: list[dict[str, Any]] = []
    user_preferences: list[dict[str, Any]] = []

    def _recall_project(budget: float) -> None:
        nonlocal recalled
        try:
            recalled = recall_memory(
                project_query,
                top_k,
                timeout_seconds=float(config["mnemosyne_timeout_seconds"]),
                caller_budget_seconds=budget,
            )
        except Exception as exc:
            debug_log("SessionStart recall failed", error=exc)

    def _enumerate_preferences(budget: float) -> None:
        nonlocal user_preferences
        user_preferences = select_preferences(
            current_project,
            config,
            caller_budget_seconds=budget,
        )

    remaining = _remaining(hook_deadline, monotonic)
    if remaining >= _MIN_CALL_BUDGET_SECONDS:
        threads = [
            threading.Thread(target=target, args=(remaining,), daemon=True)
            for target in (_enumerate_preferences, _recall_project)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=_remaining(hook_deadline, monotonic))

    project_tag = f"[project: {current_project}]".casefold()
    project_candidates = [
        memory
        for memory in recalled
        if _clean_content(memory.get("content")).casefold().startswith(project_tag)
        and str(memory.get("source", "")).casefold() not in SESSION_EXCLUDED_SOURCES
    ]
    project_facts = filter_memories(
        [project_candidates],
        float(config["session_score_floor"]),
        [memory["content"] for memory in user_preferences],
    )[0][:SESSION_PROJECT_MAX_ITEMS]
    return render_memories(
        user_preferences,
        project_facts,
        current_project,
        min(
            SESSION_HARD_MAX_CHARS,
            int(config["session_inject_max_chars"]),
        ),
    )


def _additional_context(block: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": block,
        }
    }


@exit_zero
def main(
    stream: TextIO | None = None,
    output: TextIO | None = None,
    *,
    state_dir: str | os.PathLike[str] | None = None,
    extractor: SweepExtractor | None = None,
) -> None:
    payload = parse_hook_input(stream)
    block = run_session_start(
        payload,
        state_dir=state_dir,
        extractor=extractor,
    )
    if block:
        print(
            json.dumps(_additional_context(block), separators=(",", ":")),
            file=output or sys.stdout,
        )


if __name__ == "__main__":
    raise SystemExit(main())
