"""Enumeration of the durable global Preferences Session Injection shows.

Preferences answer "how does this user work", so they must be complete and
stable, not whatever a query happens to surface. A semantic recall cannot do
that: on a 726-memory bank the meta-query Session Injection used to run
returned zero of the 55 stored global Preferences at top_k 10 and at 25.
Enumerating the export and ranking locally is both exact and cheaper than the
recall it replaces (ticket 0011).
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any

from . import mnemo, rerank
from .common import debug_log


MAX_ITEMS = 8
MAX_TOPICAL_ITEMS = 3
_NOISE_PREFIX = re.compile(
    r"^\s*(?:\[project:[^\]]+\]\s*)?"
    r"(?:\[(?:user|assistant)\]|<(?:think|analysis|reflection)>|\[memoria\b)",
    re.IGNORECASE,
)
_MEMORY_TAG = re.compile(r"</?mnemosyne-memories\b", re.IGNORECASE)


def _neutralize_memory_tags(value: str) -> str:
    return _MEMORY_TAG.sub(lambda match: f"&lt;{match.group(0)[1:]}", value)


def _is_live(row: dict[str, Any], now: datetime) -> bool:
    """Reject Memories mnemosyne's own lifecycle has already retired."""
    if row.get("superseded_by"):
        return False
    valid_until = row.get("valid_until")
    if not valid_until:
        return True
    try:
        return datetime.fromisoformat(str(valid_until)) > now
    except ValueError:
        return True


def _importance(row: dict[str, Any]) -> float:
    try:
        value = float(row.get("importance", 0.0))
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def candidates(
    rows: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Keep the live global Preferences from exported working-memory rows."""
    moment = now or datetime.now()
    accepted: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("source", "")).casefold() != "preference":
            continue
        if str(row.get("scope", "")).casefold() != "global":
            continue
        if not _is_live(row, moment):
            continue
        content = row.get("content")
        if not isinstance(content, str):
            continue
        cleaned = _neutralize_memory_tags(" ".join(content.split()))
        key = cleaned.casefold()
        if not cleaned or _NOISE_PREFIX.match(cleaned) or key in seen:
            continue
        seen.add(key)
        accepted.append(
            {
                "id": str(row.get("id", "")),
                "content": cleaned,
                "importance": _importance(row),
                "timestamp": str(row.get("timestamp", "")),
            }
        )
    return accepted


def select(
    rows: list[dict[str, Any]],
    project: str,
    config: dict[str, Any],
    *,
    max_items: int = MAX_ITEMS,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Order Preferences by project relevance, then importance, then recency.

    TEI ranks topical relevance only — it scores every Memory 0.0 for an
    abstract query — so it decides which Preferences are about the project at
    hand and nothing more. The remaining slots always come from importance, so
    a project the user has no Preferences about still gets their standing ones.
    """
    live = candidates(rows, now=now)
    if not live or max_items <= 0:
        return []

    by_importance = sorted(
        live,
        key=lambda item: (item["importance"], item["timestamp"]),
        reverse=True,
    )

    topical: list[dict[str, Any]] = []
    url = str(config.get("rerank_url", "") or "")
    if url.strip() and project.strip():
        try:
            ranked = rerank.rank(
                project,
                live,
                url=url,
                timeout_seconds=float(config.get("rerank_timeout_seconds", 1.0)),
            )
        except Exception as exc:
            debug_log("Preference rerank failed", error=exc)
            ranked = None
        if ranked:
            floor = float(config.get("rerank_score_floor", 0.20))
            topical = [
                memory
                for memory in ranked
                if float(memory.get("rerank_score", 0.0)) >= floor
            ][: min(MAX_TOPICAL_ITEMS, max_items)]

    selected = list(topical)
    chosen = {memory["content"].casefold() for memory in selected}
    for memory in by_importance:
        if len(selected) >= max_items:
            break
        if memory["content"].casefold() in chosen:
            continue
        selected.append(memory)
        chosen.add(memory["content"].casefold())
    return selected


def global_preferences(
    project: str,
    config: dict[str, Any],
    *,
    caller_budget_seconds: float,
    max_items: int = MAX_ITEMS,
) -> list[dict[str, Any]]:
    """Enumerate and rank the Preferences to inject; never raise."""
    try:
        rows = mnemo.export_working_memory(
            timeout_seconds=float(config.get("mnemosyne_timeout_seconds", 8.0)),
            caller_budget_seconds=caller_budget_seconds,
        )
        return select(rows, project, config, max_items=max_items)
    except Exception as exc:
        debug_log("Preference enumeration failed", error=exc)
        return []
