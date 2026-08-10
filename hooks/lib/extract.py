"""Time-boxed LLM extraction, Fact validation, deduplication, and storage."""

from __future__ import annotations

import json
import math
import multiprocessing
import os
import re
import secrets
import signal
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from . import mnemo, state, transcript
from .common import STATE_DIR, debug_log, load_config
from .project import project_name


OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MAX_TIMEOUT_SECONDS = 45.0
LLM_MAX_TOKENS_HARD_CAP = 2048
_CALL_HEADROOM_SECONDS = 2.0
_MIN_CALL_BUDGET_SECONDS = 1.1
_MAX_RESPONSE_BYTES = 32 * 1024
_MISSING_KEY_MARKER = ".llm-key-missing.logged"
_MEMORY_TAG = re.compile(r"</?mnemosyne-memories\b", re.IGNORECASE)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(?:api[_ -]?key|access[_ -]?token|auth[_ -]?token|password|secret)"
    r"\s*[:=]\s*[^\s,;]+"
)
_SECRET_TOKEN = re.compile(
    r"(?i)\b(?:sk-(?:or-v1-)?[a-z0-9_-]{12,}|github_pat_[a-z0-9_]{12,}|"
    r"gh[opusr]_[a-z0-9_]{12,}|AKIA[A-Z0-9]{16})\b"
)
class _LLMWallTimeout(TimeoutError):
    pass

FACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["facts"],
    "properties": {
        "facts": {
            "type": "array",
            "minItems": 0,
            "maxItems": 5,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "content",
                    "kind",
                    "scope",
                    "importance",
                ],
                "properties": {
                    "content": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1000,
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["preference", "decision", "fact", "lesson"],
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["global", "project"],
                    },
                    "importance": {
                        "type": "number",
                        "minimum": 0.0,
                        "maximum": 1.0,
                    },
                },
            },
        }
    },
}

EXTRACTION_SYSTEM_PROMPT = """\
Extract zero to five Facts that were explicitly established and will remain
useful after the current task and its implementation details are forgotten.
Keep only enduring user Preferences, project Decisions with their reasons,
discovered project Constraints, reusable Lessons, and durable Outcomes.
Never record task narration or infer a Fact merely because work was requested
or completed. Exclude edits, refactors, renames, commands, debugging steps,
test runs or results, code details, progress, and completion reports.
A one-time instruction is not a Preference. Preferences describe ongoing
working style and always use global scope. Project Decisions, Constraints,
Lessons, and Outcomes use project scope. Combine a Decision and its reason.
Do not restate the prompt and never output secrets. When uncertain, omit.
An empty list is the correct answer when there is no durable information.
Return only JSON matching the supplied strict schema."""


def _neutralize_memory_tags(value: str) -> str:
    return _MEMORY_TAG.sub(
        lambda match: f"&lt;{match.group(0)[1:]}",
        value,
    )


def _contains_secret(value: str, api_key: str = "") -> bool:
    try:
        return bool(
            (api_key and api_key in value)
            or _SECRET_ASSIGNMENT.search(value)
            or _SECRET_TOKEN.search(value)
        )
    except Exception:
        return True


def _redact_secrets(value: str, api_key: str) -> str:
    try:
        redacted = value.replace(api_key, "[REDACTED]") if api_key else value
        redacted = _SECRET_ASSIGNMENT.sub("[REDACTED]", redacted)
        return _SECRET_TOKEN.sub("[REDACTED]", redacted)
    except Exception:
        return ""


def _request_body(
    model: str,
    serialized_delta: str,
    max_tokens: int = 512,
) -> bytes:
    document = {
        "model": model,
        "temperature": 0,
        "max_tokens": max(1, min(int(max_tokens), LLM_MAX_TOKENS_HARD_CAP)),
        "messages": [
            {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "Transcript Delta:\n"
                    f"{serialized_delta}\n\n"
                    'Return {"facts": [...]} or {"facts": []}.'
                ),
            },
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "mnemosyne_facts",
                "strict": True,
                "schema": FACT_SCHEMA,
            },
        },
    }
    return json.dumps(
        document,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _perform_openrouter_request(
    body: bytes,
    api_key: str,
    timeout_seconds: float,
    url: str | None = None,
) -> str | None:
    """Execute the HTTP boundary with an explicit per-call timeout."""
    timeout = max(0.1, float(timeout_seconds))
    if threading.current_thread() is not threading.main_thread():
        return _perform_openrouter_request_in_process(
            body,
            api_key,
            timeout,
            url,
        )

    armed_alarm = False
    previous_handler: Any = None
    try:
        previous_handler = signal.getsignal(signal.SIGALRM)

        def expire(_signum: int, _frame: Any) -> None:
            raise _LLMWallTimeout("LLM wall timeout expired")

        signal.signal(signal.SIGALRM, expire)
        signal.setitimer(signal.ITIMER_REAL, timeout)
        armed_alarm = True
        return _read_openrouter_response(
            body,
            api_key,
            timeout,
            url or OPENROUTER_URL,
        )
    except Exception as exc:
        debug_log("LLM extraction request failed", error=exc)
        return None
    finally:
        if armed_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
            signal.signal(signal.SIGALRM, previous_handler)


def _read_openrouter_response(
    body: bytes,
    api_key: str,
    timeout: float,
    url: str,
) -> str | None:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if "openrouter.ai" in url:
        headers.update(
            {
                "HTTP-Referer": "https://github.com/JeffreyVdb/mnemosyne-hooks",
                "X-Title": "mnemosyne-hooks",
            }
        )
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers=headers,
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        return None
    return raw.decode("utf-8")


def _openrouter_process_worker(
    sender: Any,
    body: bytes,
    api_key: str,
    timeout: float,
    url: str,
) -> None:
    try:
        sender.send(
            _read_openrouter_response(body, api_key, timeout, url)
        )
    except BaseException:
        try:
            sender.send(None)
        except BaseException:
            pass
    finally:
        sender.close()


def _perform_openrouter_request_in_process(
    body: bytes,
    api_key: str,
    timeout: float,
    url: str | None = None,
) -> str | None:
    """Give worker-thread callers a killable wall-clock boundary."""
    process: multiprocessing.Process | None = None
    process_started = False
    receiver: Any = None
    sender: Any = None
    started = time.monotonic()
    try:
        context = multiprocessing.get_context("spawn")
        receiver, sender = context.Pipe(duplex=False)
        process = context.Process(
            target=_openrouter_process_worker,
            args=(sender, body, api_key, timeout, url or OPENROUTER_URL),
            daemon=True,
        )
        process.start()
        process_started = True
        sender.close()
        sender = None
        remaining = max(0.0, timeout - (time.monotonic() - started))
        if receiver.poll(remaining):
            return receiver.recv()
        debug_log("LLM extraction request hit its wall timeout")
        return None
    except Exception as exc:
        debug_log("LLM extraction request failed", error=exc)
        return None
    finally:
        if receiver is not None:
            receiver.close()
        if sender is not None:
            sender.close()
        if process is not None and process_started:
            if process.is_alive():
                process.terminate()
            process.join(timeout=0.2)
            if process.is_alive():
                process.kill()
                process.join(timeout=0.2)


def _parse_fact_document(content: Any, api_key: str) -> list[dict[str, Any]] | None:
    try:
        if not isinstance(content, str):
            return None
        document = json.loads(content)
        if not isinstance(document, dict) or set(document) != {"facts"}:
            return None
        raw_facts = document["facts"]
        if not isinstance(raw_facts, list) or len(raw_facts) > 5:
            return None

        facts: list[dict[str, Any]] = []
        required = {"content", "kind", "scope", "importance"}
        schema_invalid = False
        for raw in raw_facts:
            if not isinstance(raw, dict) or set(raw) != required:
                schema_invalid = True
                continue
            content_value = raw["content"]
            kind = raw["kind"]
            scope = raw["scope"]
            importance = raw["importance"]
            if (
                not isinstance(content_value, str)
                or not content_value.strip()
                or len(content_value) > 1000
                or kind not in {"preference", "decision", "fact", "lesson"}
                or scope not in {"global", "project"}
                or type(importance) not in {int, float}
                or not math.isfinite(float(importance))
                or not 0.0 <= float(importance) <= 1.0
            ):
                schema_invalid = True
                continue

            normalized_content = " ".join(content_value.split())
            if (
                _contains_secret(normalized_content, api_key)
                or "```" in normalized_content
            ):
                continue
            facts.append(
                {
                    "content": _neutralize_memory_tags(normalized_content),
                    "kind": kind,
                    "scope": scope,
                    "importance": float(importance),
                }
            )
        if schema_invalid and not facts:
            return None
        return facts
    except Exception as exc:
        debug_log("LLM returned malformed Fact JSON", error=exc)
        return None


def _api_key(config: dict[str, Any]) -> str:
    return str(
        config.get("llm_api_key") or config.get("openrouter_api_key") or ""
    ).strip()


def _chat_completions_url(config: dict[str, Any]) -> str:
    base_url = str(
        config.get("llm_base_url") or "https://openrouter.ai/api/v1"
    ).strip().rstrip("/")
    if base_url.endswith("/chat/completions"):
        return base_url
    return f"{base_url}/chat/completions"


def _call_openrouter(
    serialized_delta: str,
    config: dict[str, Any],
    caller_budget_seconds: float,
) -> list[dict[str, Any]] | None:
    try:
        available = float(caller_budget_seconds) - _CALL_HEADROOM_SECONDS
        if not math.isfinite(available) or available < 0.1:
            return None
        timeout = min(OPENROUTER_MAX_TIMEOUT_SECONDS, available)
        api_key = _api_key(config)
        body = _request_body(
            str(config.get("llm_model", "google/gemini-3.5-flash-lite")),
            _redact_secrets(serialized_delta, api_key),
            int(config.get("llm_max_tokens", 512)),
        )
        raw_response = _perform_openrouter_request(
            body,
            api_key,
            timeout,
            _chat_completions_url(config),
        )
        if raw_response is None:
            return None
        response = json.loads(raw_response)
        choices = response.get("choices") if isinstance(response, dict) else None
        if not isinstance(choices, list) or len(choices) != 1:
            return None
        choice = choices[0]
        message = choice.get("message") if isinstance(choice, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        return _parse_fact_document(content, api_key)
    except Exception as exc:
        debug_log("LLM response validation failed", error=exc)
        return None


def _state_directory(session_state: dict[str, Any]) -> str | os.PathLike[str] | None:
    value = session_state.get("_state_dir")
    return value if isinstance(value, (str, os.PathLike)) else None


def _log_missing_key_once(
    config: dict[str, Any],
    state_dir: str | os.PathLike[str] | None,
) -> None:
    if not config.get("debug", False):
        return
    descriptor: int | None = None
    try:
        directory = Path(state_dir) if state_dir is not None else STATE_DIR
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            directory / _MISSING_KEY_MARKER,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
        os.write(descriptor, b"logged\n")
        debug_log(
            "LLM API key missing; extraction disabled",
            config=config,
        )
    except FileExistsError:
        return
    except Exception:
        return
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass


def _top_score(memories: list[dict[str, Any]]) -> float:
    scores: list[float] = []
    for memory in memories:
        try:
            score = float(memory.get("score", 0.0))
            if math.isfinite(score):
                scores.append(score)
        except (AttributeError, TypeError, ValueError):
            continue
    return max(scores, default=0.0)


def extract_session_state(
    session_state: dict[str, Any],
    *,
    caller_budget_seconds: float,
) -> bool:
    """Extract and commit one session Delta; return True only after success."""
    started = time.monotonic()
    try:
        budget = float(caller_budget_seconds)
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(budget) or budget <= _CALL_HEADROOM_SECONDS:
        return False
    deadline = started + budget
    state_dir = _state_directory(session_state)
    preserve_state_mtime = bool(
        session_state.get("_preserve_state_mtime", False)
    )
    session_id = session_state.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return False

    claim_id = secrets.token_hex(16)
    claimed = state.claim_extraction(
        session_id,
        claim_id,
        state_dir,
        preserve_mtime=preserve_state_mtime,
    )
    if claimed is None:
        return False

    committed = False
    try:
        transcript_path = claimed.get("transcript_path") or session_state.get(
            "transcript_path"
        )
        if (
            not isinstance(transcript_path, str)
            or not transcript_path
            or not Path(transcript_path).is_file()
        ):
            return False
        checkpoint = claimed.get(
            "checkpoint",
            session_state.get("checkpoint", 0),
        )
        messages = transcript.parse_jsonl(transcript_path)
        delta, new_checkpoint = transcript.transcript_delta(messages, checkpoint)
        serialized = transcript.compact_serialize(delta)

        current_project = str(
            claimed.get("project") or session_state.get("project") or ""
        )
        if not current_project:
            if deadline - time.monotonic() < 4.0:
                return False
            current_project = project_name(
                str(claimed.get("cwd") or session_state.get("cwd") or os.getcwd())
            )
        current_project = _neutralize_memory_tags(
            " ".join(current_project.split())
        ).replace("]", "&#93;")

        config = load_config()
        api_key = _api_key(config)
        if not api_key:
            _log_missing_key_once(config, state_dir)
            return False

        if serialized:
            remaining = deadline - time.monotonic()
            facts = _call_openrouter(serialized, config, remaining)
            if facts is None:
                return False
        else:
            facts = []

        dedup_score = min(
            1.0,
            max(0.0, float(config.get("dedup_score", 0.50))),
        )
        mnemo_timeout = float(config.get("mnemosyne_timeout_seconds", 8.0))

        for fact in facts:
            remaining = deadline - time.monotonic()
            if remaining < _MIN_CALL_BUDGET_SECONDS:
                return False
            try:
                recalled = mnemo.recall(
                    fact["content"],
                    1,
                    timeout_seconds=mnemo_timeout,
                    caller_budget_seconds=remaining,
                )
            except Exception as exc:
                debug_log("Fact dedup recall failed", error=exc)
                return False
            if _top_score(recalled) >= dedup_score:
                continue

            content = fact["content"]
            if fact["scope"] == "project":
                content = f"[project: {current_project}] {content}"
            if _contains_secret(content, api_key):
                continue

            remaining = deadline - time.monotonic()
            if remaining < _MIN_CALL_BUDGET_SECONDS:
                return False
            try:
                stored_id = mnemo.store(
                    content,
                    fact["kind"],
                    fact["importance"],
                    scope=fact["scope"],
                    timeout_seconds=mnemo_timeout,
                    caller_budget_seconds=remaining,
                )
            except Exception as exc:
                debug_log("Fact store failed", error=exc)
                return False
            if not stored_id:
                return False

        committed = state.commit_claimed_checkpoint(
            session_id,
            claim_id,
            new_checkpoint,
            state_dir,
            preserve_mtime=preserve_state_mtime,
        )
        return committed
    except Exception as exc:
        debug_log("session extraction failed", error=exc)
        return False
    finally:
        if not committed:
            state.release_extraction(
                session_id,
                claim_id,
                state_dir,
                reset_turns=True,
                preserve_mtime=preserve_state_mtime,
            )
