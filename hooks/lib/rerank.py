"""Optional HTTP client for a local TEI cross-encoder reranker."""

from __future__ import annotations

import json
import math
import urllib.request
from typing import Any

from .common import debug_log


BATCH_SIZE = 16


def rank(
    query: str,
    memories: list[dict[str, Any]],
    *,
    url: str,
    timeout_seconds: float,
) -> list[dict[str, Any]] | None:
    """Return memories ordered by TEI score, or None when TEI is unavailable.

    None deliberately differs from an empty list: None tells the caller to
    use its local fallback ranking, while [] is a successful empty result.
    Requests are batched because TEI answers 413 for a large candidate set.
    """
    if not isinstance(query, str) or not query.strip() or not memories:
        return []
    if not isinstance(url, str) or not url.strip():
        return None
    if len(memories) <= BATCH_SIZE:
        return _rank_batch(query, memories, url=url, timeout_seconds=timeout_seconds)

    ranked: list[dict[str, Any]] = []
    for start in range(0, len(memories), BATCH_SIZE):
        batch = _rank_batch(
            query,
            memories[start : start + BATCH_SIZE],
            url=url,
            timeout_seconds=timeout_seconds,
        )
        if batch is None:
            return None
        ranked.extend(batch)
    ranked.sort(key=lambda memory: memory.get("rerank_score", 0.0), reverse=True)
    return ranked


def _rank_batch(
    query: str,
    memories: list[dict[str, Any]],
    *,
    url: str,
    timeout_seconds: float,
) -> list[dict[str, Any]] | None:
    """Rank one TEI-sized batch; None means the caller must fall back."""
    try:
        timeout = float(timeout_seconds)
        if not math.isfinite(timeout) or timeout <= 0:
            return None

        texts = [str(memory.get("content", "")) for memory in memories]
        request = urllib.request.Request(
            url.strip(),
            data=json.dumps(
                {
                    "query": query,
                    "texts": texts,
                    "raw_scores": False,
                    "truncate": True,
                    "truncation_direction": "Right",
                },
                separators=(",", ":"),
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))

        if not isinstance(payload, list) or len(payload) != len(memories):
            raise ValueError("TEI returned an incomplete result set")

        scored: list[tuple[float, int]] = []
        seen: set[int] = set()
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError("TEI result is not an object")
            index = item.get("index")
            if type(index) is not int or not 0 <= index < len(memories):
                raise ValueError("TEI result has an invalid index")
            if index in seen:
                raise ValueError("TEI result repeats an index")
            score = float(item.get("score"))
            if not math.isfinite(score):
                raise ValueError("TEI result has a non-finite score")
            seen.add(index)
            scored.append((score, index))

        ranked: list[dict[str, Any]] = []
        for score, index in sorted(scored, reverse=True):
            memory = dict(memories[index])
            memory["rerank_score"] = score
            ranked.append(memory)
        return ranked
    except Exception as exc:
        debug_log("TEI rerank failed; using local fallback", error=exc)
        return None
