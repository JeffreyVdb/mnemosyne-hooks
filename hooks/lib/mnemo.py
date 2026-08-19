"""Failure-safe subprocess wrappers for the mnemosyne CLI."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
from typing import Any

from .common import debug_log, load_config


_STORED_ID = re.compile(r"^\s*Stored:\s*(\S+)\s*$", re.MULTILINE)
_DEFAULT_CALLER_BUDGET_SECONDS = 10.0
_BUDGET_HEADROOM_SECONDS = 1.0
_MIN_TIMEOUT_SECONDS = 0.1


def _resolve_timeout(
    timeout_seconds: float | None,
    caller_budget_seconds: float,
) -> float | None:
    """Resolve a timeout that always expires before its caller's budget."""
    try:
        budget = float(caller_budget_seconds)
        if not math.isfinite(budget):
            return None
        available = budget - _BUDGET_HEADROOM_SECONDS
        if available < _MIN_TIMEOUT_SECONDS:
            return None
        configured = load_config().get("mnemosyne_timeout_seconds", 8.0)
        requested = float(configured if timeout_seconds is None else timeout_seconds)
        if not math.isfinite(requested) or requested <= 0:
            return None
        return max(_MIN_TIMEOUT_SECONDS, min(requested, available))
    except (TypeError, ValueError, OverflowError) as exc:
        debug_log("invalid mnemosyne timeout or caller budget", error=exc)
        return None


def _run(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout_seconds: float | None = None,
    caller_budget_seconds: float = _DEFAULT_CALLER_BUDGET_SECONDS,
) -> str | None:
    try:
        timeout = _resolve_timeout(timeout_seconds, caller_budget_seconds)
        if timeout is None:
            return None
        completed = subprocess.run(
            ["mnemosyne", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        if completed.returncode != 0:
            debug_log(
                f"mnemosyne {' '.join(args[:1])} failed "
                f"(exit {completed.returncode}): {completed.stderr.strip()}"
            )
            return None
        return completed.stdout
    except Exception as exc:
        debug_log(f"mnemosyne {' '.join(args[:1])} failed", error=exc)
        return None


def store(
    content: str,
    source: str = "mnemosyne-hooks",
    importance: float = 0.5,
    scope: str = "project",
    *,
    timeout_seconds: float | None = None,
    caller_budget_seconds: float = _DEFAULT_CALLER_BUDGET_SECONDS,
) -> str | None:
    """Store a memory and return its id, or None on any failure."""
    try:
        if not isinstance(content, str) or not content.strip():
            return None
        importance_value = min(1.0, max(0.0, float(importance)))
        environment = os.environ.copy()
        environment["MNEMOSYNE_DEFAULT_SCOPE"] = (
            "global" if str(scope).lower() == "global" else "session"
        )
        output = _run(
            ["store", content, str(source), str(importance_value)],
            env=environment,
            timeout_seconds=timeout_seconds,
            caller_budget_seconds=caller_budget_seconds,
        )
        if output is None:
            return None
        match = _STORED_ID.search(output)
        if not match:
            debug_log("mnemosyne store returned an unrecognized response")
            return None
        return match.group(1)
    except Exception as exc:
        debug_log("mnemosyne store wrapper failed", error=exc)
        return None


def export_working_memory(
    *,
    timeout_seconds: float | None = None,
    caller_budget_seconds: float = _DEFAULT_CALLER_BUDGET_SECONDS,
) -> list[dict[str, Any]]:
    """Return the bank's working-memory rows, or [] on any failure.

    Enumeration, not search: the CLI has no scope or source filter, and a
    semantic query cannot retrieve a diverse Preference set out of a large
    bank (ticket 0011). The export is written to a private temporary file
    because `mnemosyne export` with no argument writes into the data dir.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="mnemosyne-hooks-") as scratch:
            destination = os.path.join(scratch, "export.json")
            if _run(
                ["export", destination],
                timeout_seconds=timeout_seconds,
                caller_budget_seconds=caller_budget_seconds,
            ) is None:
                return []
            with open(destination, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        rows = payload.get("working_memory") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]
    except Exception as exc:
        debug_log("mnemosyne export wrapper failed", error=exc)
        return []


def recall(
    query: str,
    k: int = 5,
    *,
    timeout_seconds: float | None = None,
    caller_budget_seconds: float = _DEFAULT_CALLER_BUDGET_SECONDS,
) -> list[dict[str, Any]]:
    """Recall normalized results, including local ranking metadata when present."""
    try:
        if not isinstance(query, str) or not query.strip():
            return []
        top_k = max(1, int(k))
        output = _run(
            ["recall", query, str(top_k), "--json"],
            timeout_seconds=timeout_seconds,
            caller_budget_seconds=caller_budget_seconds,
        )
        if output is None:
            return []
        payload = json.loads(output)
        raw_results = payload.get("results", []) if isinstance(payload, dict) else []
        if not isinstance(raw_results, list):
            return []

        results: list[dict[str, Any]] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            memory_id = item.get("id")
            content = item.get("content")
            if memory_id is None or not isinstance(content, str):
                continue
            try:
                score = float(item.get("score", 0.0))
            except (TypeError, ValueError):
                score = 0.0
            normalized: dict[str, Any] = {
                "id": str(memory_id),
                "content": content,
                "score": score,
            }
            for key in ("source", "scope"):
                value = item.get(key)
                if isinstance(value, str):
                    normalized[key] = value
            for key in ("keyword_score", "dense_score"):
                try:
                    value = float(item[key])
                except (KeyError, TypeError, ValueError):
                    continue
                if math.isfinite(value):
                    normalized[key] = value
            results.append(normalized)
        return results
    except Exception as exc:
        debug_log("mnemosyne recall wrapper failed", error=exc)
        return []


def delete(
    memory_id: str,
    *,
    timeout_seconds: float | None = None,
    caller_budget_seconds: float = _DEFAULT_CALLER_BUDGET_SECONDS,
) -> bool:
    """Delete a memory by id, returning whether the CLI succeeded."""
    try:
        if not isinstance(memory_id, str) or not memory_id.strip():
            return False
        return (
            _run(
                ["delete", memory_id],
                timeout_seconds=timeout_seconds,
                caller_budget_seconds=caller_budget_seconds,
            )
            is not None
        )
    except Exception as exc:
        debug_log("mnemosyne delete wrapper failed", error=exc)
        return False
