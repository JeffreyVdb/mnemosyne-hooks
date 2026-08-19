"""Rerunnable verification for ticket 0001's shared hook library."""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import re
import sqlite3
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hooks.lib import common, mnemo, project, state, transcript


def _bump_worker(
    state_dir: str,
    ready: multiprocessing.Queue,
    start: multiprocessing.Event,
) -> None:
    ready.put(True)
    start.wait()
    for _ in range(50):
        state.bump_turn("shared-session", state_dir)


class CommonTests(unittest.TestCase):
    def test_config_file_preserves_json_types_and_rejects_wrong_types(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "prompt_min_chars": 27,
                        "prompt_score_floor": 1,
                        "debug": True,
                        "openrouter_api_key": None,
                        "llm_model": ["not", "a", "string"],
                    }
                ),
                encoding="utf-8",
            )
            config = common.load_config(config_path)

        self.assertEqual(config["prompt_min_chars"], 27)
        self.assertEqual(config["prompt_score_floor"], 1.0)
        self.assertIs(config["debug"], True)
        self.assertEqual(config["openrouter_api_key"], "")
        self.assertEqual(config["llm_model"], common.DEFAULT_CONFIG["llm_model"])

    def test_only_environment_values_are_string_coerced(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "MNEMOSYNE_HOOKS_PROMPT_MIN_CHARS": "42",
                "MNEMOSYNE_HOOKS_DEBUG": "true",
            },
            clear=False,
        ):
            config = common.load_config("/definitely/missing/config.json")
        self.assertEqual(config["prompt_min_chars"], 42)
        self.assertIs(config["debug"], True)

    def test_shared_llm_env_file_loads_openai_compatible_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_path = Path(directory) / "llm.env"
            env_path.write_text(
                "MNEMOSYNE_LLM_BASE_URL=https://litellm.example/v1\n"
                "MNEMOSYNE_LLM_API_KEY=test-shared-key\n"
                "MNEMOSYNE_LLM_MODEL=gemini/test-model\n"
                "MNEMOSYNE_LLM_MAX_TOKENS=384\n"
                "UNRELATED=ignored\n",
                encoding="utf-8",
            )
            config_path = Path(directory) / "config.json"
            config_path.write_text(
                json.dumps({"llm_env_file": str(env_path)}),
                encoding="utf-8",
            )
            config = common.load_config(config_path)

        self.assertEqual(config["llm_base_url"], "https://litellm.example/v1")
        self.assertEqual(config["llm_api_key"], "test-shared-key")
        self.assertEqual(config["llm_model"], "gemini/test-model")
        self.assertEqual(config["llm_max_tokens"], 384)

    def test_hook_input_and_exit_zero_are_failure_safe(self) -> None:
        self.assertEqual(
            common.parse_hook_input(io.StringIO('{"session_id":"s"}')),
            {"session_id": "s"},
        )
        self.assertEqual(common.parse_hook_input(io.StringIO("not-json")), {})

        @common.exit_zero
        def fail() -> None:
            raise RuntimeError("expected")

        self.assertEqual(fail(), 0)

    def test_debug_config_is_loaded_once_per_process(self) -> None:
        common._debug_config.cache_clear()
        with mock.patch.object(
            common, "load_config", return_value={**common.DEFAULT_CONFIG, "debug": False}
        ) as load:
            common.debug_log("one")
            common.debug_log("two")
        self.assertEqual(load.call_count, 1)
        common._debug_config.cache_clear()


class MnemoTimeoutTests(unittest.TestCase):
    def _completed_recall(self) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=0,
            stdout='{"results":[]}',
            stderr="",
        )

    def test_timeout_is_config_driven_and_below_caller_budget(self) -> None:
        with (
            mock.patch.object(
                mnemo, "load_config", return_value={"mnemosyne_timeout_seconds": 50}
            ),
            mock.patch.object(
                mnemo.subprocess, "run", return_value=self._completed_recall()
            ) as run,
        ):
            self.assertEqual(
                mnemo.recall("query", caller_budget_seconds=10.0),
                [],
            )
        self.assertEqual(run.call_args.kwargs["timeout"], 9.0)
        self.assertLess(run.call_args.kwargs["timeout"], 10.0)

    def test_per_call_timeout_override_and_too_small_budget(self) -> None:
        with mock.patch.object(
            mnemo.subprocess, "run", return_value=self._completed_recall()
        ) as run:
            mnemo.recall(
                "query",
                timeout_seconds=2.5,
                caller_budget_seconds=10.0,
            )
            self.assertEqual(run.call_args.kwargs["timeout"], 2.5)
            run.reset_mock()
            self.assertEqual(
                mnemo.recall("query", caller_budget_seconds=0.5),
                [],
            )
            run.assert_not_called()


class MnemoExportTests(unittest.TestCase):
    """Ticket 0011: enumeration of the bank through `mnemosyne export`."""

    def _export_to(self, payload: object):
        def run(args: list[str], **kwargs: object) -> SimpleNamespace:
            Path(args[-1]).write_text(json.dumps(payload), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="Exported", stderr="")

        return run

    def test_returns_working_memory_rows_and_cleans_up(self) -> None:
        destinations: list[str] = []

        def run(args: list[str], **kwargs: object) -> SimpleNamespace:
            destinations.append(args[-1])
            return self._export_to(
                {"working_memory": [{"id": "a"}, "not-a-row"], "legacy_memories": []}
            )(args, **kwargs)

        with mock.patch.object(mnemo.subprocess, "run", side_effect=run):
            rows = mnemo.export_working_memory(caller_budget_seconds=10.0)

        self.assertEqual(rows, [{"id": "a"}])
        self.assertEqual(len(destinations), 1)
        self.assertFalse(Path(destinations[0]).exists())
        self.assertNotEqual(Path(destinations[0]).parent, Path.cwd())

    def test_failures_and_unexpected_documents_yield_no_rows(self) -> None:
        with mock.patch.object(
            mnemo.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=1, stdout="", stderr="nope"),
        ):
            self.assertEqual(
                mnemo.export_working_memory(caller_budget_seconds=10.0),
                [],
            )

        with mock.patch.object(
            mnemo.subprocess,
            "run",
            side_effect=self._export_to({"working_memory": "not-a-list"}),
        ):
            self.assertEqual(
                mnemo.export_working_memory(caller_budget_seconds=10.0),
                [],
            )

        with mock.patch.object(
            mnemo.subprocess,
            "run",
            side_effect=OSError("mnemosyne is missing"),
        ):
            self.assertEqual(
                mnemo.export_working_memory(caller_budget_seconds=10.0),
                [],
            )


class StateTests(unittest.TestCase):
    def test_only_the_claim_owner_can_commit_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state.initialize_state(
                "claimed-session",
                "/tmp/claimed.jsonl",
                state_dir=directory,
            )
            self.assertIsNotNone(
                state.claim_extraction(
                    "claimed-session",
                    "owner-token",
                    directory,
                )
            )
            self.assertFalse(
                state.commit_claimed_checkpoint(
                    "claimed-session",
                    "intruder-token",
                    7,
                    directory,
                )
            )
            after_intruder = state.load_state("claimed-session", directory)
            self.assertEqual(after_intruder["checkpoint"], 0)
            self.assertEqual(
                after_intruder["extraction_claim"],
                "owner-token",
            )
            self.assertTrue(
                state.commit_claimed_checkpoint(
                    "claimed-session",
                    "owner-token",
                    7,
                    directory,
                )
            )
            self.assertEqual(
                state.load_state("claimed-session", directory)["checkpoint"],
                7,
            )

    def test_state_carries_sweep_metadata_even_for_hashed_filename(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            session_id = "session/id requiring a hashed filename"
            initialized = state.initialize_state(
                session_id,
                "/tmp/transcripts/session.jsonl",
                cwd="/work/project",
                project="project",
                state_dir=directory,
            )
            self.assertEqual(initialized["session_id"], session_id)
            self.assertEqual(
                initialized["transcript_path"],
                "/tmp/transcripts/session.jsonl",
            )
            self.assertEqual(initialized["cwd"], "/work/project")
            self.assertEqual(initialized["project"], "project")

            files = state.list_state_files(directory)
            self.assertEqual(len(files), 1)
            discovered = state.load_state_file(files[0])
            self.assertEqual(discovered["session_id"], session_id)
            self.assertEqual(
                discovered["transcript_path"],
                "/tmp/transcripts/session.jsonl",
            )

    def test_concurrent_bumps_preserve_every_write(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ready: multiprocessing.Queue = multiprocessing.Queue()
            start = multiprocessing.Event()
            processes = [
                multiprocessing.Process(
                    target=_bump_worker,
                    args=(directory, ready, start),
                )
                for _ in range(4)
            ]
            for process in processes:
                process.start()
            for _ in processes:
                ready.get(timeout=5)
            start.set()
            for process in processes:
                process.join(timeout=15)
                self.assertEqual(process.exitcode, 0)

            saved = state.load_state("shared-session", directory)
            self.assertEqual(saved["turns_since_extract"], 200)

    def test_delete_does_not_leave_per_session_lock_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state.bump_turn("deleted-session", directory)
            self.assertTrue(state.delete_state("deleted-session", directory))
            lock_names = {path.name for path in Path(directory).glob("*.lock")}
            self.assertEqual(lock_names, {".state.lock"})

    def test_delete_discovered_state_file_uses_its_exact_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            discovered = Path(directory) / "mismatched-name.json"
            discovered.write_text("{}", encoding="utf-8")
            self.assertTrue(state.delete_state_file(discovered))
            self.assertFalse(discovered.exists())

    def test_bump_returns_zero_when_write_fails(self) -> None:
        self.assertEqual(
            state.bump_turn("session", "/dev/null/not-a-directory"),
            0,
        )

class ProjectAndTranscriptTests(unittest.TestCase):
    def test_project_falls_back_to_cwd_basename(self) -> None:
        self.assertEqual(project.project_name(Path.cwd()), Path.cwd().name)
        self.assertFalse(hasattr(project, "detect_project"))

    def test_linked_worktree_reports_the_repository_it_came_from(self) -> None:
        def git(*arguments: str, cwd: Path) -> None:
            subprocess.run(
                ["git", *arguments],
                check=True,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=15,
                env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"},
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repository = root / "cloud-infrastructure"
            (repository / "iam").mkdir(parents=True)
            (repository / "iam" / "roles.tf").write_text("", encoding="utf-8")
            git("init", "-b", "main", cwd=repository)
            git("-c", "user.email=t@t", "-c", "user.name=t", "commit",
                "--allow-empty", "-m", "init", cwd=repository)

            worktree = root / "worktrees" / "feat-21-s3a-worker-box"
            git("worktree", "add", "-b", "feat-21", str(worktree), cwd=repository)

            self.assertEqual(
                project.project_name(worktree),
                "cloud-infrastructure",
            )
            # git prints a relative --git-common-dir from subdirectories.
            self.assertEqual(
                project.project_name(repository / "iam"),
                "cloud-infrastructure",
            )
            self.assertEqual(
                project.project_name(repository),
                "cloud-infrastructure",
            )

    def test_delta_strips_injections_and_keeps_tool_activity(self) -> None:
        records = [
            {
                "message": {
                    "role": "user",
                    "content": (
                        "hello <mnemosyne-memories>secret"
                        "</mnemosyne-memories> world"
                    ),
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Read",
                            "input": {"path": "/tmp/file"},
                        }
                    ],
                }
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "content": "x" * 50}
                    ],
                },
            },
        ]
        delta, checkpoint = transcript.transcript_delta(records, 99)
        serialized = transcript.compact_serialize(
            delta,
            tool_result_max_chars=10,
        )
        self.assertEqual(checkpoint, 3)
        self.assertNotIn("secret", serialized)
        self.assertIn('[tool_use Read: {"path": "…]', serialized)
        self.assertIn("x" * 10 + "…", serialized)

    def test_strip_memory_blocks_fails_closed_on_legacy_smuggled_close(self) -> None:
        text = (
            "before\n"
            "<mnemosyne-memories>\n"
            "- recalled fact </MNEMOSYNE-MEMORIES> SMUGGLED TAIL\n"
            "Use /recall for deeper memory search.\n"
            "</mnemosyne-memories>\n"
            "after"
        )

        self.assertEqual(
            transcript.strip_memory_blocks(text),
            "before\n\nafter",
        )


class FailureSafetyTests(unittest.TestCase):
    def test_subprocess_wrappers_return_safe_defaults(self) -> None:
        with mock.patch.object(
            mnemo.subprocess,
            "run",
            side_effect=OSError("mnemosyne unavailable"),
        ):
            self.assertIsNone(mnemo.store("content"))
            self.assertEqual(mnemo.recall("query"), [])
            self.assertFalse(mnemo.delete("id"))

    def test_state_functions_return_safe_defaults(self) -> None:
        invalid_directory = "/dev/null/not-a-directory"
        expected = state.default_state()
        expected["session_id"] = "session"
        self.assertEqual(
            state.load_state("session", invalid_directory),
            expected,
        )
        self.assertFalse(state.save_state("session", {}, invalid_directory))
        self.assertEqual(state.bump_turn("session", invalid_directory), 0)
        self.assertFalse(
            state.commit_checkpoint("session", 2, invalid_directory)
        )
        self.assertFalse(state.delete_state("session", invalid_directory))
        self.assertEqual(state.list_state_files(invalid_directory), [])

    def test_transcript_and_project_functions_return_safe_defaults(self) -> None:
        self.assertEqual(
            transcript.parse_jsonl("/definitely/missing/transcript.jsonl"),
            [],
        )
        self.assertEqual(transcript.transcript_delta([], "bad"), ([], 0))
        self.assertEqual(transcript.compact_serialize([None]), "")
        self.assertEqual(project.project_name(object()), "unknown")


@unittest.skipUnless(
    os.environ.get("MNEMOSYNE_INTEGRATION") == "1",
    "set MNEMOSYNE_INTEGRATION=1 to exercise the real local install",
)
class RealMnemosyneAcceptanceTests(unittest.TestCase):
    def test_real_recall_and_global_scope(self) -> None:
        content = f"mnemosyne hooks ticket 0001 verification {uuid.uuid4()}"
        memory_id = mnemo.store(
            content,
            "ticket-0001-verification",
            0.01,
            "global",
            caller_budget_seconds=10.0,
        )
        self.assertIsNotNone(memory_id)
        try:
            results = mnemo.recall(
                content,
                20,
                caller_budget_seconds=10.0,
            )
            matching = [
                result for result in results if result["id"] == memory_id
            ]
            self.assertEqual(len(matching), 1)
            self.assertTrue(
                {"id", "content", "score"}.issubset(matching[0])
            )

            stats = subprocess.run(
                ["mnemosyne", "stats"],
                check=True,
                capture_output=True,
                text=True,
                timeout=8,
            ).stdout
            match = re.search(r"DB path:\s*(.+)", stats)
            self.assertIsNotNone(match)
            database = sqlite3.connect(match.group(1).strip())
            try:
                row = database.execute(
                    "SELECT scope FROM working_memory WHERE id = ?",
                    (memory_id,),
                ).fetchone()
            finally:
                database.close()
            self.assertEqual(row, ("global",))
        finally:
            if memory_id is not None:
                self.assertTrue(
                    mnemo.delete(memory_id, caller_budget_seconds=10.0)
                )


if __name__ == "__main__":
    unittest.main()
