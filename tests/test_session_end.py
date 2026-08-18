"""Rerunnable verification for ticket 0005's SessionEnd Flush hook."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import session_end, session_start
from hooks.lib import common, extract, state


def _config(**overrides: object) -> dict[str, object]:
    return {
        **common.DEFAULT_CONFIG,
        "openrouter_api_key": "test-openrouter-key",
        **overrides,
    }


def _payload(
    transcript_path: Path,
    session_id: str = "end-session",
) -> dict[str, object]:
    return {
        "cwd": str(transcript_path.parent / "portable-project"),
        "hook_event_name": "SessionEnd",
        "session_id": session_id,
        "transcript_path": str(transcript_path),
    }


def _write_transcript(path: Path, *contents: str) -> None:
    records = [
        {
            "type": "user" if index % 2 == 0 else "assistant",
            "message": {
                "role": "user" if index % 2 == 0 else "assistant",
                "content": content,
            },
        }
        for index, content in enumerate(contents)
    ]
    path.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
    )


def _openrouter_response(facts: list[dict[str, object]]) -> str:
    return json.dumps(
        {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({"facts": facts}),
                    }
                }
            ]
        }
    )


class SessionEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._repo_state_entries = cls._state_entries()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            leaked = cls._state_entries() - cls._repo_state_entries
            for entry in leaked:
                entry.unlink(missing_ok=True)
            if leaked:
                raise AssertionError(
                    "SessionEnd tests leaked files into common.STATE_DIR: "
                    f"{leaked!r}"
                )
        finally:
            super().tearDownClass()

    @staticmethod
    def _state_entries() -> set[Path]:
        try:
            return set(common.STATE_DIR.iterdir())
        except OSError:
            return set()

    def _invoke(
        self,
        payload: dict[str, object],
        directory: str,
        *,
        config: dict[str, object],
    ) -> tuple[int, str]:
        output = io.StringIO()
        stdout = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            mock.patch.object(
                extract,
                "load_config",
                return_value=config,
            ),
        ):
            result = session_end.main(
                io.StringIO(json.dumps(payload)),
                output,
                state_dir=directory,
            )
        self.assertEqual(stdout.getvalue(), "")
        return result, output.getvalue()

    def test_unexpected_failure_is_silent_and_exit_zero(self) -> None:
        output = io.StringIO()
        stdout = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            mock.patch.object(
                session_end,
                "parse_hook_input",
                side_effect=RuntimeError("test failure"),
            ),
        ):
            result = session_end.main(io.StringIO("{}"), output)

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(output.getvalue(), "")

    def test_budget_leaves_one_second_of_headroom(self) -> None:
        self.assertGreaterEqual(session_end.HOOK_BUDGET_SECONDS, 27.0)
        self.assertLess(session_end.HOOK_BUDGET_SECONDS, 30.0)

    def test_contended_state_claim_skips_extraction_and_keeps_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "claimed.jsonl"
            _write_transcript(transcript_path, "A remaining durable Fact.")
            state.initialize_state(
                "end-session",
                transcript_path,
                state_dir=directory,
            )
            path = state.state_path("end-session", directory)

            with state.claim_state_file(path) as claimed:
                self.assertTrue(claimed)
                with mock.patch.object(
                    session_end.extract,
                    "extract_session_state",
                ) as seam:
                    result, output = self._invoke(
                        _payload(transcript_path),
                        directory,
                        config=_config(),
                    )

                self.assertTrue(path.exists())

            self.assertEqual(result, 0)
            self.assertEqual(output, "")
            seam.assert_not_called()

    def test_flush_extracts_below_turn_gate_and_removes_state(self) -> None:
        fact = {
            "content": "The project chose SQLite for crash-safe local state.",
            "kind": "decision",
            "scope": "project",
            "importance": 0.8,
        }
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "three-turns.jsonl"
            _write_transcript(
                transcript_path,
                "We need durable state.",
                "SQLite is available locally.",
                "Use SQLite for crash-safe state.",
            )
            state.initialize_state(
                "end-session",
                transcript_path,
                cwd=str(Path(directory) / "portable-project"),
                project="portable-project",
                state_dir=directory,
            )
            state.update_state(
                "end-session",
                lambda current: {**current, "turns_since_extract": 3},
                directory,
            )

            with (
                mock.patch.object(
                    extract,
                    "_perform_openrouter_request",
                    return_value=_openrouter_response([fact]),
                ) as request,
                mock.patch.object(extract.mnemo, "recall", return_value=[]),
                mock.patch.object(
                    extract.mnemo,
                    "store",
                    return_value="memory-1",
                ) as store,
            ):
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(extract_every_n_turns=10),
                )

            self.assertFalse(state.state_path("end-session", directory).exists())

        self.assertEqual(result, 0)
        self.assertEqual(output, "")
        request.assert_called_once()
        store.assert_called_once()

    def test_fully_extracted_delta_is_deleted_without_an_llm_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "flushed.jsonl"
            _write_transcript(transcript_path, "Already covered.", "Still covered.")
            state.initialize_state(
                "end-session",
                transcript_path,
                state_dir=directory,
            )
            self.assertTrue(state.commit_checkpoint("end-session", 2, directory))
            path = state.state_path("end-session", directory)

            with (
                mock.patch.object(session_end.extract, "extract_session_state") as seam,
                mock.patch.object(extract, "_perform_openrouter_request") as request,
            ):
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(),
                )

            self.assertFalse(path.exists())

        self.assertEqual(result, 0)
        self.assertEqual(output, "")
        seam.assert_not_called()
        request.assert_not_called()

    def test_large_delta_exercises_serialization_cap_inside_budget(self) -> None:
        captured: list[tuple[str, float]] = []

        def fake_call(
            serialized: str,
            _config_value: dict[str, object],
            remaining: float,
            _candidates: list[tuple[str, str]] | None = None,
        ) -> list[dict[str, object]]:
            captured.append((serialized, remaining))
            return []

        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "large.jsonl"
            _write_transcript(
                transcript_path,
                *(
                    f"durable transcript line {index} " + "x" * 120
                    for index in range(700)
                ),
            )
            state.initialize_state(
                "end-session",
                transcript_path,
                project="portable-project",
                state_dir=directory,
            )

            started = time.monotonic()
            with (
                mock.patch.object(
                    extract,
                    "_call_openrouter",
                    side_effect=fake_call,
                ),
                mock.patch.object(
                    extract.transcript,
                    "compact_serialize",
                    wraps=extract.transcript.compact_serialize,
                ) as compact,
            ):
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(),
                )
            elapsed = time.monotonic() - started

            self.assertFalse(state.state_path("end-session", directory).exists())

        self.assertEqual(result, 0)
        self.assertEqual(output, "")
        self.assertLess(elapsed, session_end.HOOK_BUDGET_SECONDS)
        self.assertEqual(compact.call_count, 1)
        self.assertEqual(len(captured), 1)
        serialized, remaining = captured[0]
        self.assertEqual(len(serialized), 30_001)
        self.assertTrue(serialized.endswith("…"))
        self.assertGreater(remaining, 0.0)
        self.assertLessEqual(remaining, session_end.HOOK_BUDGET_SECONDS)

    def test_flush_threads_remaining_budget_into_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "budget.jsonl"
            _write_transcript(transcript_path, "A remaining durable Fact.")
            state.initialize_state(
                "end-session",
                transcript_path,
                state_dir=directory,
            )

            with mock.patch.object(
                session_end.extract,
                "extract_session_state",
                return_value=True,
            ) as seam:
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(),
                )

            budget = seam.call_args.kwargs["caller_budget_seconds"]

        self.assertEqual(result, 0)
        self.assertEqual(output, "")
        self.assertGreater(budget, 0.0)
        self.assertLess(budget, session_end.HOOK_BUDGET_SECONDS)

    def test_flush_skips_extraction_without_minimum_remaining_budget(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "no-budget.jsonl"
            _write_transcript(transcript_path, "A remaining durable Fact.")
            state.initialize_state(
                "end-session",
                transcript_path,
                state_dir=directory,
            )

            with (
                mock.patch.object(
                    session_end.time,
                    "monotonic",
                    side_effect=[100.0, 127.0, 127.0],
                ),
                mock.patch.object(
                    session_end.extract,
                    "extract_session_state",
                ) as seam,
            ):
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(),
                )

        self.assertEqual(result, 0)
        self.assertEqual(output, "")
        seam.assert_not_called()

    def test_exhausted_budget_deletes_empty_identity_orphan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "orphan.jsonl"
            _write_transcript(transcript_path, "A remaining durable Fact.")
            path = state.state_path("end-session", directory)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        **state.default_state(),
                        "transcript_path": str(transcript_path),
                    }
                ),
                encoding="utf-8",
            )

            with (
                mock.patch.object(
                    session_end.time,
                    "monotonic",
                    side_effect=[100.0, 127.0, 127.0],
                ),
                mock.patch.object(
                    session_end.extract,
                    "extract_session_state",
                ) as seam,
            ):
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(),
                )

            self.assertFalse(path.exists())

        self.assertEqual(result, 0)
        self.assertEqual(output, "")
        seam.assert_not_called()

    def test_session_end_and_sweep_do_not_double_extract(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        request_calls: list[int] = []
        sweep_results: list[int] = []

        def blocking_request(
            _body: bytes,
            _api_key: str,
            _timeout_seconds: float,
            _url: str,
        ) -> str:
            request_calls.append(1)
            entered.set()
            if len(request_calls) == 1:
                release.wait(timeout=5)
            return _openrouter_response([])

        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "concurrent.jsonl"
            _write_transcript(transcript_path, "A remaining durable Fact.")
            state.initialize_state(
                "end-session",
                transcript_path,
                project="portable-project",
                state_dir=directory,
            )
            payload = _payload(transcript_path)

            def run_sweep() -> None:
                entered.wait(timeout=5)
                sweep_results.append(
                    session_start.sweep_stale_state(
                        "different-current-session",
                        started_at=time.time(),
                        deadline=time.monotonic() + 5,
                        state_dir=directory,
                        stale_after_seconds=0,
                    )
                )
                release.set()

            # Ticket 0009 tracks the inode-replacement lock defect. This test
            # asserts the actual protection that remains: Sweep may claim the
            # replacement inode, but claim_extraction prevents double LLM work.
            sweep_thread = threading.Thread(target=run_sweep)
            sweep_thread.start()
            with mock.patch.object(
                extract,
                "_perform_openrouter_request",
                side_effect=blocking_request,
            ):
                result, output = self._invoke(
                    payload,
                    directory,
                    config=_config(),
                )
            sweep_thread.join(timeout=5)

            self.assertFalse(sweep_thread.is_alive())
            self.assertFalse(state.state_path("end-session", directory).exists())

        self.assertEqual(result, 0)
        self.assertEqual(output, "")
        self.assertEqual(sweep_results, [0])
        self.assertEqual(len(request_calls), 1)

    def test_failed_extraction_retains_valid_state_for_future_sweep(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "retry.jsonl"
            _write_transcript(transcript_path, "A Fact whose Extraction failed.")
            state.initialize_state(
                "end-session",
                transcript_path,
                state_dir=directory,
            )
            path = state.state_path("end-session", directory)

            with mock.patch.object(
                session_end.extract,
                "extract_session_state",
                return_value=False,
            ):
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(),
                )

            self.assertTrue(path.exists())

        self.assertEqual(result, 0)
        self.assertEqual(output, "")

    def test_empty_stored_identity_uses_payload_for_real_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "payload-identity.jsonl"
            _write_transcript(transcript_path, "A remaining durable Fact.")
            path = state.state_path("end-session", directory)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        **state.default_state(),
                        "transcript_path": str(transcript_path),
                        "project": "portable-project",
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.object(
                extract,
                "_perform_openrouter_request",
                return_value=_openrouter_response([]),
            ) as request:
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(),
                )

            self.assertFalse(path.exists())

        self.assertEqual(result, 0)
        self.assertEqual(output, "")
        request.assert_called_once()

    def test_custom_state_dir_is_threaded_to_real_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "custom-state-dir.jsonl"
            _write_transcript(transcript_path, "A remaining durable Fact.")
            state.initialize_state(
                "end-session",
                transcript_path,
                project="portable-project",
                state_dir=directory,
            )

            with mock.patch.object(
                extract,
                "_perform_openrouter_request",
                return_value=_openrouter_response([]),
            ) as request:
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(),
                )

            self.assertFalse(state.state_path("end-session", directory).exists())
            self.assertEqual(self._state_entries(), self._repo_state_entries)

        self.assertEqual(result, 0)
        self.assertEqual(output, "")
        request.assert_called_once()

    def test_failed_extraction_drops_state_without_session_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript_path = Path(directory) / "malformed.jsonl"
            _write_transcript(transcript_path, "A remaining Fact.")
            path = state.state_path("end-session", directory)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        **state.default_state(),
                        "transcript_path": str(transcript_path),
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.object(
                session_end.extract,
                "extract_session_state",
                return_value=False,
            ):
                result, output = self._invoke(
                    _payload(transcript_path),
                    directory,
                    config=_config(),
                )

            self.assertFalse(path.exists())

        self.assertEqual(result, 0)
        self.assertEqual(output, "")


if __name__ == "__main__":
    unittest.main()
