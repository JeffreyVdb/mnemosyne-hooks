"""Live end-to-end checks for ticket 0011 against an isolated Mnemosyne bank.

These tests shell out to the real `mnemosyne` CLI. They never touch the user's
bank: `MNEMOSYNE_DATA_DIR` plus `MNEMOSYNE_BANK` redirect every call into a
temporary directory, verified by the first assertion of the seeding step. The
extraction half additionally needs a live LLM endpoint and skips without one.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from hooks.lib import state


REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = REPO_ROOT / "hooks"
PROJECT = "research"
WRITE_BANK = "e2e-write"

PREFERENCES = [
    "Jeff runs every agent session inside a Herdr workspace, one workspace per task.",
    "Jeff writes commit messages in Conventional Commits format.",
    "Research always starts with the tavily and parallel web search skills before "
    "reading anything local.",
    "Never install a binary with a piped remote shell script.",
]
PROJECT_JUNK = [
    (
        "Company is an AI startup in Gent, Belgium based on recruiter email context",
        "decision",
    ),
    (
        "Key requirements: 5+ years DevOps/SRE experience in production SaaS, deep "
        "GitLab CI/CD expertise, Kubernetes production experience",
        "decision",
    ),
    (
        "Mission: audit current setup, define performance plan, implement "
        "optimizations across GitLab CI/CD, Kubernetes, and cloud infrastructure",
        "decision",
    ),
    (
        "Cold EC2 start can take tens of seconds; InfraManager handles "
        "stopped-starting-running transitions",
        "lesson",
    ),
    (
        "impeccable plugin last updated 2026-07-30, git commit "
        "9a949fb543d44cfb406f61bcab99d95d7f12cf1d",
        "decision",
    ),
    (
        "Self-hosted environments are in public beta on Team and Enterprise plans "
        "and are off by default",
        "decision",
    ),
]

RESEARCH_TRANSCRIPT = [
    (
        "user",
        "Read this recruiter mail and tell me what the role is. Also: from now on, "
        "when I ask you to research something, always search the web with the "
        "tavily skills first before you read anything local.",
    ),
    (
        "assistant",
        "Understood — web search first from now on. The mail is from an AI startup "
        "in Ghent, Belgium hiring a freelance DevOps/SRE for 5+ years of GitLab "
        "CI/CD and Kubernetes work, starting with an audit of their setup.",
    ),
    (
        "user",
        "And check whether their self-hosted environments feature is generally "
        "available yet.",
    ),
    (
        "assistant",
        "It is not: self-hosted environments are in public beta on Team and "
        "Enterprise plans, off by default, and an owner has to enable them. Their "
        "changelog entry is dated 2026-07-30 at commit 9a949fb543d4.",
    ),
]


def _mnemosyne_available() -> bool:
    return shutil.which("mnemosyne") is not None


def _llm_env() -> dict[str, str]:
    """Live LLM settings, or {} when none are configured or billing is opt-out.

    The extraction half spends real tokens on every run, so it stays behind an
    explicit switch: `MNEMOSYNE_HOOKS_E2E=1`. The rest of this module only
    shells out to the local CLI and always runs.
    """
    if os.environ.get("MNEMOSYNE_HOOKS_E2E", "").strip() not in {"1", "true", "yes"}:
        return {}
    env_file = Path.home() / ".config" / "mnemosyne" / "llm.env"
    if env_file.is_file():
        return {"MNEMOSYNE_HOOKS_LLM_ENV_FILE": str(env_file)}
    key = os.environ.get("MNEMOSYNE_LLM_API_KEY", "").strip()
    if not key:
        return {}
    return {
        "MNEMOSYNE_HOOKS_LLM_ENV_FILE": "",
        "MNEMOSYNE_HOOKS_LLM_API_KEY": key,
        "MNEMOSYNE_HOOKS_LLM_BASE_URL": os.environ.get(
            "MNEMOSYNE_LLM_BASE_URL",
            "https://openrouter.ai/api/v1",
        ),
        "MNEMOSYNE_HOOKS_LLM_MODEL": os.environ.get(
            "MNEMOSYNE_LLM_MODEL",
            "google/gemini-3.5-flash-lite",
        ),
    }


@unittest.skipUnless(_mnemosyne_available(), "mnemosyne CLI is not installed")
class LiveInjectionTests(unittest.TestCase):
    """Ticket 0011 against a real bank, seeded to look like the reported one."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._directory = tempfile.TemporaryDirectory(prefix="mnemosyne-hooks-e2e-")
        cls.root = Path(cls._directory.name)
        cls.data_dir = cls.root / "bank"
        cls.data_dir.mkdir()
        # Mirror the installed layout so the hook resolves its own config and
        # state under the temporary root instead of the repository.
        cls.scripts = cls.root / "install" / "scripts"
        cls.scripts.parent.mkdir()
        shutil.copytree(HOOKS_DIR, cls.scripts)
        cls.env = {
            **os.environ,
            "MNEMOSYNE_DATA_DIR": str(cls.data_dir),
            "MNEMOSYNE_BANK": "e2e",
            "PYTHONPATH": str(REPO_ROOT),
        }
        for content in PREFERENCES:
            cls._store(content, "preference", "global")
        for content, kind in PROJECT_JUNK:
            cls._store(f"[project: {PROJECT}] {content}", kind, "session")
        # The isolated bank must be the only one that was written.
        cls.assertIsolated()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._directory.cleanup()

    @classmethod
    def _store(cls, content: str, kind: str, scope: str) -> None:
        completed = subprocess.run(
            ["mnemosyne", "store", content, kind, "1.0"],
            env={**cls.env, "MNEMOSYNE_DEFAULT_SCOPE": scope},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if completed.returncode != 0 or "Stored:" not in completed.stdout:
            raise unittest.SkipTest(f"mnemosyne store failed: {completed.stderr}")

    @classmethod
    def assertIsolated(cls) -> None:
        if not (cls.data_dir / "banks" / "e2e" / "mnemosyne.db").is_file():
            raise unittest.SkipTest("mnemosyne ignored MNEMOSYNE_DATA_DIR/BANK")

    def _run_session_start(self, cwd: Path, **env: str) -> str:
        payload = {
            "session_id": "e2e-session",
            "transcript_path": str(self.root / "missing.jsonl"),
            "cwd": str(cwd),
            "hook_event_name": "SessionStart",
            "source": "startup",
        }
        completed = subprocess.run(
            [sys.executable, str(self.scripts / "session_start.py")],
            input=json.dumps(payload),
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        if not completed.stdout.strip():
            return ""
        document = json.loads(completed.stdout)
        return document["hookSpecificOutput"]["additionalContext"]

    def test_session_start_leads_with_preferences_and_caps_project_facts(self) -> None:
        project_dir = self.root / PROJECT
        project_dir.mkdir(exist_ok=True)

        block = self._run_session_start(project_dir)

        self.assertIn("User preferences:", block)
        self.assertIn("Project 'research':", block)
        for preference in PREFERENCES:
            self.assertIn(preference, block)
        project_section = block.split("Project 'research':", 1)[1]
        project_lines = [
            line for line in project_section.splitlines() if line.startswith("- ")
        ]
        self.assertLessEqual(len(project_lines), 4)
        # Preferences are rendered before any project material.
        self.assertLess(
            block.index("User preferences:"),
            block.index("Project 'research':"),
        )
        # At most four of the six seeded junk Facts can reach the context.
        junk_shown = [
            content
            for content, _kind in PROJECT_JUNK
            if content.split(";")[0][:40] in block
        ]
        self.assertLessEqual(len(junk_shown), 4)

    def test_project_relevant_preference_leads_when_tei_ranks(self) -> None:
        rerank_url = os.environ.get("MNEMOSYNE_HOOKS_RERANK_URL", "")
        if not rerank_url:
            self.skipTest("no TEI reranker configured for this run")
        project_dir = self.root / PROJECT
        project_dir.mkdir(exist_ok=True)

        block = self._run_session_start(project_dir, MNEMOSYNE_HOOKS_RERANK_URL=rerank_url)

        preferences = [
            line[2:]
            for line in block.splitlines()
            if line.startswith("- ") and line[2:] in PREFERENCES
        ]
        self.assertTrue(preferences)
        self.assertIn("tavily", preferences[0])

    def test_extraction_files_subject_matter_as_reference(self) -> None:
        settings = _llm_env()
        if not settings:
            self.skipTest("set MNEMOSYNE_HOOKS_E2E=1 with an LLM endpoint to run")

        transcript_path = self.root / "research.jsonl"
        transcript_path.write_text(
            "".join(
                json.dumps({"message": {"role": role, "content": content}}) + "\n"
                for role, content in RESEARCH_TRANSCRIPT
            ),
            encoding="utf-8",
        )
        subject_matter = ("gent", "ghent", "public beta", "9a949fb", "recruiter")
        kept: list[dict[str, object]] = []
        stored: list[dict[str, object]] = []
        # One sampled call can drop a Fact; the invariant under test is that
        # subject matter is only ever filed as `reference`, on every attempt.
        for attempt in range(3):
            self._extract_once(f"e2e-extract-{attempt}", transcript_path, settings)
            stored = self._new_memories()
            for memory in stored:
                content = str(memory["content"]).casefold()
                if any(term in content for term in subject_matter):
                    self.assertEqual(
                        str(memory.get("source", "")),
                        "reference",
                        f"subject matter injected at session start: {memory['content']}",
                    )
            kept = [
                memory
                for memory in stored
                if "tavily" in str(memory["content"]).casefold()
            ]
            if kept:
                break

        # The working-style instruction inside the same transcript is the one
        # thing worth keeping, and it belongs to the global Preference section.
        self.assertTrue(kept, f"the stated Preference was dropped: {stored}")
        self.assertEqual(str(kept[0].get("source", "")), "preference")
        self.assertEqual(str(kept[0].get("scope", "")), "global")

    def _extract_once(
        self,
        session_id: str,
        transcript_path: Path,
        settings: dict[str, str],
    ) -> None:
        state_dir = self.root / "state"
        state_dir.mkdir(exist_ok=True)
        state.initialize_state(
            session_id,
            transcript_path,
            cwd=str(self.root / PROJECT),
            project=PROJECT,
            state_dir=state_dir,
        )
        driver = "\n".join(
            [
                "import json, sys",
                f"sys.path.insert(0, {str(REPO_ROOT)!r})",
                "from hooks.lib import extract, state",
                f"session_state = state.load_state({session_id!r}, {str(state_dir)!r})",
                f"session_state['_state_dir'] = {str(state_dir)!r}",
                "print(json.dumps({'ok': extract.extract_session_state("
                "session_state, caller_budget_seconds=55.0)}))",
            ]
        )
        completed = subprocess.run(
            [sys.executable, "-c", driver],
            # A separate bank: the seeded read-path Preferences would otherwise
            # dedup-skip the very Fact this test wants the extractor to keep.
            env={**self.env, **settings, "MNEMOSYNE_BANK": WRITE_BANK},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(json.loads(completed.stdout)["ok"], completed.stderr)

    def _new_memories(self) -> list[dict[str, object]]:
        """Everything the extraction bank holds; the seeds live in the other."""
        destination = self.root / "export.json"
        completed = subprocess.run(
            ["mnemosyne", "export", str(destination)],
            env={**self.env, "MNEMOSYNE_BANK": WRITE_BANK},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(destination.read_text(encoding="utf-8"))["working_memory"]


if __name__ == "__main__":
    unittest.main()
