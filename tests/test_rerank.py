"""Tests for the optional local TEI reranker client."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from hooks.lib import rerank


class _Response:
    def __init__(self, payload: object) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


class RerankTests(unittest.TestCase):
    def test_posts_tei_schema_and_orders_by_score(self) -> None:
        memories = [
            {"id": "a", "content": "first"},
            {"id": "b", "content": "second"},
        ]
        response = _Response(
            [{"index": 0, "score": 0.1}, {"index": 1, "score": 0.9}]
        )
        with mock.patch.object(
            rerank.urllib.request,
            "urlopen",
            return_value=response,
        ) as urlopen:
            ranked = rerank.rank(
                "query",
                memories,
                url="http://127.0.0.1:8082/rerank",
                timeout_seconds=0.75,
            )

        self.assertIsNotNone(ranked)
        self.assertEqual([item["id"] for item in ranked or []], ["b", "a"])
        self.assertEqual((ranked or [])[0]["rerank_score"], 0.9)
        request = urlopen.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(body["query"], "query")
        self.assertEqual(body["texts"], ["first", "second"])
        self.assertIs(body["raw_scores"], False)
        self.assertIs(body["truncate"], True)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 0.75)

    def test_invalid_or_unavailable_service_returns_fallback_signal(self) -> None:
        with mock.patch.object(
            rerank.urllib.request,
            "urlopen",
            side_effect=OSError("offline"),
        ):
            self.assertIsNone(
                rerank.rank(
                    "query",
                    [{"id": "a", "content": "first"}],
                    url="http://127.0.0.1:8082/rerank",
                    timeout_seconds=1.0,
                )
            )

        with mock.patch.object(
            rerank.urllib.request,
            "urlopen",
            return_value=_Response([]),
        ):
            self.assertIsNone(
                rerank.rank(
                    "query",
                    [{"id": "a", "content": "first"}],
                    url="http://127.0.0.1:8082/rerank",
                    timeout_seconds=1.0,
                )
            )
