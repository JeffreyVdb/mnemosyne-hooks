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

from . import mnemo, preferences, state, transcript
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
_NOISE_PREFIX = re.compile(
    r"^\s*(?:\[project:[^\]]+\]\s*)?"
    r"(?:\[(?:user|assistant)\]|<(?:think|analysis|reflection)>|\[memoria\b)",
    re.IGNORECASE,
)
_MAX_CANDIDATES = 15
_MAX_SUPERSEDES_PER_FACT = 5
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
                    "supersedes",
                ],
                "properties": {
                    "content": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1000,
                    },
                    "kind": {
                        "type": "string",
                        "enum": [
                            "preference",
                            "decision",
                            "fact",
                            "lesson",
                            "reference",
                        ],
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
                    "supersedes": {
                        "type": "array",
                        "maxItems": 5,
                        "items": {"type": "string"},
                    },
                },
            },
        }
    },
}

EXTRACTION_SYSTEM_PROMPT = """\
Extract zero to five Facts that will still be useful in a later session, once
the current task and its implementation details are forgotten.
Kinds, and nothing may be filed under a kind it does not fit:
preference — an enduring way the user wants work done; always global scope.
decision — a choice the user or team made about this project, with its reason.
fact — a durable constraint of this project's own system.
lesson — a reusable insight learned from this project's own behavior.
reference — durable subject matter the session read, researched, browsed, or
was told about: company or role descriptions, third-party product behavior,
release or beta status, pricing, upstream versions, dates, and commit hashes.
The first four kinds are shown at the start of every later session, so they may
only ever describe the user, their team, their tools, their working style, or
this project's own code, configuration, decisions, or process. Anything about
the outside world is a reference, however durable or decision-like it sounds.
"Company X is an AI startup in Ghent" and "Feature Y is in public beta on Team
plans" are references, never decisions, facts, or lessons.
A rule the user states about future work — "from now on", "always", "never",
"prefer", "start by" — is a preference and must always be extracted; it is the
single most valuable thing in a transcript. Anything about how the user works
is a global preference even when it was said while working on one project.
Every other kind uses project scope.
Never record task narration or infer a Fact merely because work was requested
or completed. Exclude edits, refactors, renames, commands, debugging steps,
test runs or results, code details, progress, and completion reports.
A one-time instruction is not a Preference.
Do not restate the prompt and never output secrets. When uncertain, omit.
An empty list is the correct answer when there is no durable information.
Existing memories may be listed with their ids. When a new Fact contradicts,
reverses, or updates one of them, list that id in the Fact's supersedes array.
Never supersede a memory that is merely related to a new Fact, and leave
supersedes empty when uncertain or when no memories are listed.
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


def _candidate_block(candidates: list[tuple[str, str]]) -> str:
    """Render the supersession candidates, tag-neutralized, one id per line."""
    if not candidates:
        return ""
    lines = "\n".join(
        f"{memory_id}: {_neutralize_memory_tags(content)}"
        for memory_id, content in candidates
    )
    return f"Existing memories:\n{lines}\n\n"


def _request_body(
    model: str,
    serialized_delta: str,
    max_tokens: int = 512,
    candidates: list[tuple[str, str]] | None = None,
    disable_reasoning: bool = False,
) -> bytes:
    document: dict[str, Any] = {
        "model": model,
        "temperature": 0,
        "max_tokens": max(1, min(int(max_tokens), LLM_MAX_TOKENS_HARD_CAP)),
        "messages": [
            {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"{_candidate_block(candidates or [])}"
                    "Transcript Delta:\n"
                    f"{serialized_delta}\n\n"
                    "List every rule the user stated about future work first, "
                    "then any other durable Fact. "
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
    if disable_reasoning:
        # Opt-in: some reasoning models spend the whole token budget thinking and
        # return content: null with finish_reason "length". Others reject the
        # switch with a 400 ("Reasoning is mandatory for this endpoint"), so this
        # stays off by default. OpenRouter defines the field; other endpoints
        # never see it.
        document["reasoning"] = {"enabled": False}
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


def _parsed_supersedes(value: Any) -> list[str]:
    """Read a Fact's supersedes list leniently; a missing key means nothing."""
    if not isinstance(value, list):
        if value is not None:
            debug_log("Fact supersedes was not a list; ignored")
        return []
    ids: list[str] = []
    for item in value[:_MAX_SUPERSEDES_PER_FACT]:
        if isinstance(item, str) and item.strip():
            ids.append(item.strip())
        else:
            debug_log("Fact supersedes contained a non-id entry; dropped")
    return ids


def _validated_supersedes(
    ids: list[str],
    candidate_ids: set[str],
) -> list[str]:
    """Honor only ids this run put in front of the model."""
    validated: list[str] = []
    for memory_id in ids:
        if memory_id in candidate_ids and memory_id not in validated:
            validated.append(memory_id)
        elif memory_id not in candidate_ids:
            debug_log("Fact superseded an id outside the candidate set; dropped")
    return validated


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
        accepted_keys = (required, required | {"supersedes"})
        schema_invalid = False
        for raw in raw_facts:
            if not isinstance(raw, dict) or set(raw) not in accepted_keys:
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
                or kind not in {
                    "preference",
                    "decision",
                    "fact",
                    "lesson",
                    "reference",
                }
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
                    "supersedes": _parsed_supersedes(raw.get("supersedes")),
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
    candidates: list[tuple[str, str]] | None = None,
) -> list[dict[str, Any]] | None:
    try:
        available = float(caller_budget_seconds) - _CALL_HEADROOM_SECONDS
        if not math.isfinite(available) or available < 0.1:
            return None
        timeout = min(OPENROUTER_MAX_TIMEOUT_SECONDS, available)
        api_key = _api_key(config)
        shown = candidates or []
        url = _chat_completions_url(config)
        body = _request_body(
            str(config.get("llm_model", "google/gemini-3.5-flash-lite")),
            _redact_secrets(serialized_delta, api_key),
            int(config.get("llm_max_tokens", 512)),
            shown,
            bool(config.get("llm_disable_reasoning", False)) and "openrouter.ai" in url,
        )
        raw_response = _perform_openrouter_request(
            body,
            api_key,
            timeout,
            url,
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
        facts = _parse_fact_document(content, api_key)
        if facts is None:
            return None
        candidate_ids = {memory_id for memory_id, _content in shown}
        for fact in facts:
            fact["supersedes"] = _validated_supersedes(
                fact["supersedes"],
                candidate_ids,
            )
        return facts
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


def _candidate_content(memory: dict[str, Any]) -> str:
    content = memory.get("content")
    if not isinstance(content, str):
        return ""
    cleaned = _neutralize_memory_tags(" ".join(content.split()))
    return "" if _NOISE_PREFIX.match(cleaned) else cleaned


def supersession_candidates(
    project: str,
    config: dict[str, Any],
    caller_budget_seconds: float,
) -> list[tuple[str, str]]:
    """Recall the Memories a new Fact could supersede; never raise.

    Mirrors Session Injection: the project recall and its Project Tag filter,
    plus the enumerated global Preferences injection now shows. Any failure
    yields no candidates, which degrades to plain extraction.
    """
    try:
        remaining = float(caller_budget_seconds)
        if not math.isfinite(remaining) or remaining < _MIN_CALL_BUDGET_SECONDS:
            return []
        top_k = max(1, int(config.get("recall_top_k", 10)))
        timeout = float(config.get("mnemosyne_timeout_seconds", 8.0))
        recalled: list[dict[str, Any]] = []
        injected_preferences: list[dict[str, Any]] = []

        def _recall_project() -> None:
            nonlocal recalled
            try:
                recalled = mnemo.recall(
                    f"[project: {project}] {project}",
                    top_k,
                    timeout_seconds=timeout,
                    caller_budget_seconds=remaining,
                )
            except Exception as exc:
                debug_log("Supersession candidate recall failed", error=exc)

        def _enumerate_preferences() -> None:
            nonlocal injected_preferences
            injected_preferences = preferences.global_preferences(
                project,
                config,
                caller_budget_seconds=remaining,
            )

        threads = [
            threading.Thread(target=target, daemon=True)
            for target in (_enumerate_preferences, _recall_project)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=remaining)

        project_tag = f"[project: {project}]".casefold()
        ordered = [
            memory
            for memory in recalled
            if _candidate_content(memory).casefold().startswith(project_tag)
        ] + injected_preferences

        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()
        for memory in ordered:
            memory_id = str(memory.get("id", "") or "")
            content = _candidate_content(memory)
            if not memory_id or not content or memory_id in seen:
                continue
            seen.add(memory_id)
            candidates.append((memory_id, content))
            if len(candidates) >= _MAX_CANDIDATES:
                break
        return candidates
    except Exception as exc:
        debug_log("Supersession candidate recall failed", error=exc)
        return []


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


def _top_hit(memories: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the highest-scoring recall hit, or None when there is none."""
    best: dict[str, Any] | None = None
    best_score = -math.inf
    for memory in memories:
        if not isinstance(memory, dict):
            continue
        try:
            score = float(memory.get("score", 0.0))
        except (TypeError, ValueError):
            continue
        if math.isfinite(score) and score > best_score:
            best, best_score = memory, score
    return best


def _delete_superseded(
    memory_ids: list[str],
    timeout_seconds: float,
    deadline: float,
) -> None:
    """Delete superseded Memories best-effort; never block the Checkpoint."""
    for memory_id in memory_ids:
        remaining = deadline - time.monotonic()
        if remaining < _MIN_CALL_BUDGET_SECONDS:
            debug_log("Superseded memory left in place: out of budget")
            return
        try:
            deleted = mnemo.delete(
                memory_id,
                timeout_seconds=timeout_seconds,
                caller_budget_seconds=remaining,
            )
        except Exception as exc:
            debug_log("Superseded memory delete failed", error=exc)
            continue
        if not deleted:
            debug_log("Superseded memory delete failed")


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

        mnemo_timeout = float(config.get("mnemosyne_timeout_seconds", 8.0))

        if serialized:
            candidates: list[tuple[str, str]] = []
            if config.get("supersede", True):
                candidates = supersession_candidates(
                    current_project,
                    config,
                    deadline - time.monotonic(),
                )
            remaining = deadline - time.monotonic()
            facts = _call_openrouter(serialized, config, remaining, candidates)
            if facts is None:
                return False
        else:
            facts = []

        dedup_score = min(
            1.0,
            max(0.0, float(config.get("dedup_score", 0.50))),
        )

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
            superseded = fact.get("supersedes") or []
            top = _top_hit(recalled)
            if _top_score(recalled) >= dedup_score and (
                top is None or str(top.get("id", "")) not in superseded
            ):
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

            _delete_superseded(superseded, mnemo_timeout, deadline)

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
