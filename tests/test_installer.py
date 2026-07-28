"""Acceptance tests for ticket 0007's installer."""

from __future__ import annotations

import hashlib
import json
import os
import select
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

from hooks.lib.common import DEFAULT_CONFIG


REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / "install.sh"
REGRESSION_HASHES = {
    "sha256:8ebcd1924140e1184f2bbc15355a4d4768433d3e2cb3cea0bad82aac29031572",
    "sha256:18e7f14dd60831719398ae78d7311cb04784a7bac846b04c1c6758222c5b58da",
}
EVENT_LABELS = {
    "SessionStart": "session_start",
    "UserPromptSubmit": "user_prompt_submit",
    "Stop": "stop",
}


def codex_hash(event: str, group: dict, handler: dict) -> str:
    """Test transcription of the documented Codex trust preimage."""
    timeout = handler.get("timeout", 600)
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        timeout = 600
    normalized = {
        "event_name": EVENT_LABELS[event],
        "hooks": [{
            "async": handler.get("async", False) is True,
            "command": handler["command"],
            "timeout": max(timeout, 1),
            "type": "command",
        }],
    }
    if isinstance(group.get("matcher"), str):
        normalized["matcher"] = group["matcher"]
    if isinstance(handler.get("statusMessage"), str):
        normalized["hooks"][0]["statusMessage"] = handler["statusMessage"]
    limit = handler.get("additionalContextLimit")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit != 2500:
        normalized["hooks"][0]["additionalContextLimit"] = limit
    payload = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    return "sha256:" + hashlib.sha256(payload).hexdigest()


class InstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.bin = self.home / "test-bin"
        self.bin.mkdir()
        mnemosyne = self.bin / "mnemosyne"
        mnemosyne.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        mnemosyne.chmod(0o755)
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
        }
        self.env.pop("OPENROUTER_API_KEY", None)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def run_installer(
        self,
        *arguments: str,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(INSTALLER), *arguments],
            cwd=REPO,
            env=env or self.env,
            text=True,
            capture_output=True,
            timeout=20,
        )

    def make_agents(self) -> None:
        (self.home / ".claude").mkdir()
        (self.home / ".codex").mkdir()

    def tree_snapshot(self) -> dict[str, tuple[str, bytes | None]]:
        snapshot = {}
        for path in sorted(self.home.rglob("*")):
            relative = str(path.relative_to(self.home))
            if path.is_symlink():
                snapshot[relative] = ("link", os.readlink(path).encode())
            elif path.is_dir():
                snapshot[relative] = ("dir", None)
            else:
                snapshot[relative] = ("file", path.read_bytes())
        return snapshot

    def write_foreign_configs(self) -> tuple[bytes, bytes, bytes]:
        self.make_agents()
        claude_handler = (
            b'{ "type" : "command", "command" : "foreign-claude --keep", '
            b'"timeout" : 9 }'
        )
        claude = (
            b'{\n  "enabledPlugins": {"mnemosyne-foreign": true},\n'
            b'  "extraKnownMarketplaces": {"mnemosyne": {"source": "foreign"}},\n'
            b'  "hooks": {"SessionStart": [{ "matcher" : "startup", "hooks" : [\n'
            b"    " + claude_handler + b"\n  ] }]}\n}\n"
        )
        (self.home / ".claude/settings.json").write_bytes(claude)

        codex_handler = (
            b'{ "type" : "command", "command" : "foreign-codex --keep", '
            b'"timeout" : 11 }'
        )
        codex = (
            b'{\n "hooks" : {\n  "SessionStart" : [\n'
            b'   { "matcher" : "startup", "hooks" : [ '
            + codex_handler
            + b" ] }\n  ]\n }\n}\n"
        )
        (self.home / ".codex/hooks.json").write_bytes(codex)
        foreign_hash = codex_hash(
            "SessionStart",
            {"matcher": "startup"},
            {"type": "command", "command": "foreign-codex --keep", "timeout": 11},
        )
        state_block = (
            f'[hooks.state."{self.home}/.codex/hooks.json:session_start:0:0"]\n'.encode()
            + b"enabled = true # keep this exact comment\n"
            + f'trusted_hash = "{foreign_hash}"\n'.encode()
        )
        config = (
            b'theme = "dark"\n\n[features]\nother = true\n\n'
            + state_block
            + b'\n[foreign]\nvalue = "unchanged"\n'
        )
        (self.home / ".codex/config.toml").write_bytes(config)
        return claude_handler, codex_handler, state_block

    def assert_success(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def assert_foreign_codex_trust_is_valid(self) -> None:
        hooks_path = self.home / ".codex/hooks.json"
        hooks = json.loads(hooks_path.read_text())
        config = tomllib.loads((self.home / ".codex/config.toml").read_text())
        states = config.get("hooks", {}).get("state", {})
        checked = 0
        for event, groups in hooks.get("hooks", {}).items():
            if event not in EVENT_LABELS or not isinstance(groups, list):
                continue
            for group_index, group in enumerate(groups):
                if not isinstance(group, dict):
                    continue
                for handler_index, handler in enumerate(group.get("hooks", [])):
                    command = handler.get("command") if isinstance(handler, dict) else None
                    if (
                        handler.get("type") != "command"
                        or not isinstance(command, str)
                        or ".mnemosyne-hooks" in command
                    ):
                        continue
                    key = (
                        f"{hooks_path}:{EVENT_LABELS[event]}:"
                        f"{group_index}:{handler_index}"
                    )
                    self.assertIn(key, states)
                    self.assertEqual(
                        states[key]["trusted_hash"],
                        codex_hash(event, group, handler),
                    )
                    checked += 1
        self.assertGreater(checked, 0)

    def test_defaults_match_runtime_source_of_truth(self) -> None:
        defaults = json.loads((REPO / "config.defaults.json").read_text())
        self.assertEqual(defaults, DEFAULT_CONFIG)

    def test_install_twice_is_identical_and_does_not_duplicate(self) -> None:
        self.make_agents()
        self.assert_success(self.run_installer())
        first = self.tree_snapshot()
        self.assert_success(self.run_installer())
        self.assertEqual(self.tree_snapshot(), first)

        claude = json.loads((self.home / ".claude/settings.json").read_text())
        codex = json.loads((self.home / ".codex/hooks.json").read_text())
        self.assertEqual(
            {event: len(groups) for event, groups in claude["hooks"].items()},
            {"SessionStart": 1, "UserPromptSubmit": 1, "Stop": 1, "SessionEnd": 1},
        )
        self.assertEqual(
            {event: len(groups) for event, groups in codex["hooks"].items()},
            {"SessionStart": 1, "UserPromptSubmit": 1, "Stop": 1},
        )

    def test_foreign_hook_and_state_bytes_survive_install_and_uninstall(self) -> None:
        claude_handler, codex_handler, state_block = self.write_foreign_configs()
        self.assert_success(self.run_installer())
        self.assertIn(claude_handler, (self.home / ".claude/settings.json").read_bytes())
        self.assertIn(codex_handler, (self.home / ".codex/hooks.json").read_bytes())
        self.assertIn(state_block, (self.home / ".codex/config.toml").read_bytes())

        self.assert_success(self.run_installer("--uninstall"))
        claude_after = (self.home / ".claude/settings.json").read_bytes()
        codex_after = (self.home / ".codex/hooks.json").read_bytes()
        config_after = (self.home / ".codex/config.toml").read_bytes()
        self.assertIn(claude_handler, claude_after)
        self.assertIn(codex_handler, codex_after)
        self.assertIn(state_block, config_after)
        claude_data = json.loads(claude_after)
        self.assertEqual(claude_data["enabledPlugins"], {"mnemosyne-foreign": True})
        self.assertEqual(
            claude_data["extraKnownMarketplaces"],
            {"mnemosyne": {"source": "foreign"}},
        )

    def test_codex_registration_asymmetry_indices_and_trust_hashes(self) -> None:
        _, _, state_block = self.write_foreign_configs()
        self.assert_success(self.run_installer())
        hooks = json.loads((self.home / ".codex/hooks.json").read_text())
        self.assertEqual(hooks["hooks"]["SessionStart"][0]["matcher"], "startup")
        self.assertIn("foreign-codex", hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"])
        self.assertIn("mnemosyne-hooks", hooks["hooks"]["SessionStart"][1]["hooks"][0]["command"])
        self.assertNotIn("SessionEnd", hooks["hooks"])
        config = (self.home / ".codex/config.toml").read_text()
        self.assertIn(state_block.decode(), config)
        self.assertIn(":session_start:1:0", config)
        self.assertIn(":user_prompt_submit:0:0", config)
        self.assertIn(":stop:0:0", config)
        self.assertEqual(config.count('trusted_hash = "sha256:'), 4)
        parsed_config = tomllib.loads(config)
        states = parsed_config["hooks"]["state"]
        for event, groups in hooks["hooks"].items():
            for group_index, group in enumerate(groups):
                for handler_index, handler in enumerate(group["hooks"]):
                    if "mnemosyne-hooks" not in handler.get("command", ""):
                        continue
                    key = (
                        f"{self.home}/.codex/hooks.json:{EVENT_LABELS[event]}:"
                        f"{group_index}:{handler_index}"
                    )
                    self.assertEqual(
                        states[key]["trusted_hash"],
                        codex_hash(event, group, handler),
                    )

    def test_written_hashes_reproduce_regression_vectors(self) -> None:
        (self.home / ".codex").mkdir()
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        regression_handlers = [
            {
                "type": "command",
                "command": "printf 'startup\\n'",
                "timeout": 10,
            },
            {
                "type": "command",
                "command": "printf 'startup matched\\n'",
            },
        ]
        groups = [
            {"hooks": [owned, regression_handlers[0]]},
            {"matcher": "startup", "hooks": [owned, regression_handlers[1]]},
        ]
        hooks_path = self.home / ".codex/hooks.json"
        hooks_path.write_text(json.dumps({"hooks": {"SessionStart": groups}}))
        config_lines = []
        for index in range(2):
            config_lines.extend([
                f'[hooks.state."{hooks_path}:session_start:{index}:1"]',
                'trusted_hash = "sha256:old"',
                "",
            ])
        (self.home / ".codex/config.toml").write_text("\n".join(config_lines))

        self.assert_success(self.run_installer("--codex-only"))
        written = tomllib.loads(
            (self.home / ".codex/config.toml").read_text()
        )["hooks"]["state"]
        actual = {
            written[f"{hooks_path}:session_start:{index}:0"]["trusted_hash"]
            for index in range(2)
        }
        self.assertEqual(actual, REGRESSION_HASHES)

    @unittest.skipUnless(shutil.which("codex"), "codex binary is not installed")
    def test_real_codex_hooks_list_reports_clean_install_trusted(self) -> None:
        (self.home / ".codex").mkdir()
        self.assert_success(self.run_installer("--codex-only"))
        env = {
            **os.environ,
            "CODEX_HOME": str(self.home / ".codex"),
        }
        process = subprocess.Popen(
            [shutil.which("codex"), "app-server", "--enable", "hooks"],
            cwd="/tmp",
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "installer-test", "version": "0.0.1"},
                    "capabilities": {"experimentalApi": True},
                },
            },
            {
                "jsonrpc": "2.0",
                "method": "initialized",
                "params": {},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "hooks/list",
                "params": {"cwds": ["/tmp"]},
            },
        ]
        try:
            assert process.stdin is not None
            assert process.stdout is not None
            process.stdin.write(
                "".join(json.dumps(request) + "\n" for request in requests)
            )
            process.stdin.flush()  # Keep stdin open until hooks/list answers.
            deadline = time.monotonic() + 15
            response = None
            while time.monotonic() < deadline:
                readable, _, _ = select.select(
                    [process.stdout], [], [], deadline - time.monotonic()
                )
                if not readable:
                    break
                line = process.stdout.readline()
                if not line:
                    break
                message = json.loads(line)
                if message.get("id") == 2:
                    response = message
                    break
            self.assertIsNotNone(response, "hooks/list did not answer")
            entries = response["result"]["data"][0]
            self.assertEqual(entries["errors"], [])
            self.assertEqual(entries["warnings"], [])
            self.assertEqual(len(entries["hooks"]), 3)
            self.assertEqual(
                {hook["trustStatus"] for hook in entries["hooks"]},
                {"trusted"},
            )
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            if process.stdin is not None:
                process.stdin.close()
            if process.stdout is not None:
                process.stdout.close()

    def test_codex_mixed_group_keeps_foreign_hook_indices(self) -> None:
        (self.home / ".codex").mkdir()
        marker_command = (
            f"python3 '{self.home}/.mnemosyne-hooks/scripts/old.py'"
        )
        handlers = [
            {"type": "command", "command": marker_command},
            {"type": "command", "command": "foreign-one"},
            {"type": "command", "command": marker_command + " second"},
            {"type": "command", "command": "foreign-two"},
        ]
        (self.home / ".codex/hooks.json").write_text(
            json.dumps(
                {"hooks": {"SessionStart": [{"hooks": handlers}]}},
                indent=2,
            )
            + "\n"
        )
        foreign_states = (
            f'[hooks.state."{self.home}/.codex/hooks.json:session_start:0:1"]\n'
            f'trusted_hash = "{codex_hash("SessionStart", {"hooks": [handlers[1]]}, handlers[1])}"\n\n'
            f'[hooks.state."{self.home}/.codex/hooks.json:session_start:0:3"]\n'
            f'trusted_hash = "{codex_hash("SessionStart", {"hooks": [handlers[3]]}, handlers[3])}"\n'
        ).encode()
        (self.home / ".codex/config.toml").write_bytes(foreign_states)

        self.assert_success(self.run_installer("--codex-only"))
        installed = json.loads((self.home / ".codex/hooks.json").read_text())
        installed_groups = installed["hooks"]["SessionStart"]
        self.assertEqual(installed_groups[0]["hooks"][0]["command"], "foreign-one")
        self.assertEqual(installed_groups[1]["hooks"][0]["command"], "foreign-two")
        self.assertIn(
            "mnemosyne-hooks",
            installed["hooks"]["SessionStart"][-1]["hooks"][0]["command"],
        )
        self.assert_foreign_codex_trust_is_valid()

        self.assert_success(self.run_installer("--uninstall", "--codex-only"))
        uninstalled = json.loads((self.home / ".codex/hooks.json").read_text())
        remaining_groups = uninstalled["hooks"]["SessionStart"]
        self.assertEqual(remaining_groups[0]["hooks"][0]["command"], "foreign-one")
        self.assertEqual(remaining_groups[1]["hooks"][0]["command"], "foreign-two")
        self.assert_foreign_codex_trust_is_valid()

    def test_codex_uninstall_keeps_later_foreign_matcher_index(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        foreign = {"type": "command", "command": "foreign-later", "timeout": 7}
        foreign_group = {"matcher": "startup", "hooks": [foreign]}
        hooks_path.write_text(json.dumps({
            "hooks": {"SessionStart": [{"hooks": [owned]}, foreign_group]},
        }))
        foreign_key = f"{hooks_path}:session_start:1:0"
        (self.home / ".codex/config.toml").write_text(
            f'[hooks.state."{foreign_key}"]\n'
            f'trusted_hash = "{codex_hash("SessionStart", foreign_group, foreign)}"\n'
        )

        self.assert_success(self.run_installer("--uninstall", "--codex-only"))
        groups = json.loads(hooks_path.read_text())["hooks"]["SessionStart"]
        self.assertEqual(groups[0]["hooks"], [])
        self.assertEqual(groups[1]["hooks"][0]["command"], "foreign-later")
        self.assert_foreign_codex_trust_is_valid()

    def test_duplicate_foreign_values_do_not_corrupt_json_restoration(self) -> None:
        self.make_agents()
        owned = f"python3 '{self.home}/.mnemosyne-hooks/scripts/old.py'"
        document = """{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {"type": "command", "command": %s},
          {

            "type": "command",
            "command": "foreign-A",
            "timeout": 3
          }
        ]
      },
      {"hooks":[{"type":"command","command":"foreign-A","timeout":3}]}
    ]
  }
}
""" % json.dumps(owned)
        (self.home / ".claude/settings.json").write_text(document)
        (self.home / ".codex/hooks.json").write_text(document)

        self.assert_success(self.run_installer())
        for path in (
            self.home / ".claude/settings.json",
            self.home / ".codex/hooks.json",
        ):
            parsed = json.loads(path.read_text())
            foreign = [
                handler
                for group in parsed["hooks"]["SessionStart"]
                for handler in group["hooks"]
                if handler.get("command") == "foreign-A"
            ]
            self.assertEqual(len(foreign), 2)

    def test_inline_hooks_state_collision_is_replaced_without_duplicate_toml(
        self,
    ) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        foreign = {"type": "command", "command": "foreign-keepme", "timeout": 3}
        hooks_path.write_text(json.dumps({
            "hooks": {"SessionStart": [{"hooks": [foreign]}]},
        }))
        colliding_key = f"{hooks_path}:session_start:1:0"
        (self.home / ".codex/config.toml").write_text(
            'model = "gpt-5.6-sol"\n\n'
            "[features]\nhooks = true\n\n"
            "[hooks.state]\n"
            f'"{colliding_key}" = {{ trusted_hash = "sha256:stale" }}\n'
        )

        self.assert_success(self.run_installer("--codex-only"))
        parsed = tomllib.loads((self.home / ".codex/config.toml").read_text())
        self.assertEqual(parsed["model"], "gpt-5.6-sol")
        self.assertNotEqual(
            parsed["hooks"]["state"][colliding_key]["trusted_hash"],
            "sha256:stale",
        )

    def test_mixed_group_install_is_identical_on_second_run(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        foreign = {"type": "command", "command": "foreign-mixed", "timeout": 4}
        group = {"hooks": [owned, foreign]}
        hooks_path.write_text(json.dumps({
            "hooks": {"SessionStart": [group]},
        }))
        old_key = f"{hooks_path}:session_start:0:1"
        (self.home / ".codex/config.toml").write_text(
            f'[hooks.state."{old_key}"]\n'
            f'trusted_hash = "{codex_hash("SessionStart", group, foreign)}"\n'
        )

        self.assert_success(self.run_installer("--codex-only"))
        first = self.tree_snapshot()
        self.assert_success(self.run_installer("--codex-only"))
        self.assertEqual(self.tree_snapshot(), first)

    def test_uninstall_removes_owned_codex_trust_entries(self) -> None:
        (self.home / ".codex").mkdir()
        self.assert_success(self.run_installer("--codex-only"))
        config_path = self.home / ".codex/config.toml"
        installed_states = tomllib.loads(config_path.read_text())["hooks"]["state"]
        self.assertEqual(len(installed_states), 3)

        self.assert_success(self.run_installer("--uninstall", "--codex-only"))
        uninstalled = tomllib.loads(config_path.read_text())
        self.assertEqual(uninstalled.get("hooks", {}).get("state", {}), {})

    def test_moved_foreign_hook_leaves_no_orphan_trust_key(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        foreign = {"type": "command", "command": "foreign-moved", "timeout": 8}
        group = {"hooks": [owned, foreign]}
        hooks_path.write_text(json.dumps({
            "hooks": {"SessionStart": [group]},
        }))
        old_key = f"{hooks_path}:session_start:0:1"
        (self.home / ".codex/config.toml").write_text(
            f'[hooks.state."{old_key}"]\n'
            f'trusted_hash = "{codex_hash("SessionStart", group, foreign)}"\n'
        )

        self.assert_success(self.run_installer("--codex-only"))
        states = tomllib.loads(
            (self.home / ".codex/config.toml").read_text()
        )["hooks"]["state"]
        new_key = f"{hooks_path}:session_start:0:0"
        self.assertNotIn(old_key, states)
        self.assertIn(new_key, states)

    def test_moved_foreign_status_message_is_in_trust_hash(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        foreign = {
            "type": "command",
            "command": "foreign-status",
            "timeout": 5,
            "statusMessage": "Loading thing",
        }
        group = {"matcher": "startup|resume", "hooks": [owned, foreign]}
        hooks_path.write_text(json.dumps({
            "hooks": {"SessionStart": [group]},
        }))
        old_key = f"{hooks_path}:session_start:0:1"
        (self.home / ".codex/config.toml").write_text(
            f'[hooks.state."{old_key}"]\n'
            f'trusted_hash = "{codex_hash("SessionStart", group, foreign)}"\n'
        )

        self.assert_success(self.run_installer("--codex-only"))
        installed_group = json.loads(
            hooks_path.read_text()
        )["hooks"]["SessionStart"][0]
        new_key = f"{hooks_path}:session_start:0:0"
        states = tomllib.loads(
            (self.home / ".codex/config.toml").read_text()
        )["hooks"]["state"]
        self.assertEqual(
            states[new_key]["trusted_hash"],
            codex_hash("SessionStart", installed_group, foreign),
        )

    def test_moved_foreign_state_preserves_disabled_flag(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        foreign = {"type": "command", "command": "foreign-disabled", "timeout": 6}
        group = {"hooks": [owned, foreign]}
        hooks_path.write_text(json.dumps({
            "hooks": {"SessionStart": [group]},
        }))
        old_key = f"{hooks_path}:session_start:0:1"
        (self.home / ".codex/config.toml").write_text(
            f'[hooks.state."{old_key}"]\n'
            "enabled = false\n"
            f'trusted_hash = "{codex_hash("SessionStart", group, foreign)}"\n'
        )

        self.assert_success(self.run_installer("--codex-only"))
        states = tomllib.loads(
            (self.home / ".codex/config.toml").read_text()
        )["hooks"]["state"]
        new_key = f"{hooks_path}:session_start:0:0"
        self.assertNotIn(old_key, states)
        self.assertIs(states[new_key]["enabled"], False)

    def test_claude_stop_is_async_and_session_end_is_registered(self) -> None:
        (self.home / ".claude").mkdir()
        self.assert_success(self.run_installer())
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        stop = settings["hooks"]["Stop"][0]["hooks"][0]
        self.assertIs(stop["async"], True)
        self.assertEqual(stop["timeout"], 60)
        self.assertIn("session_end.py", settings["hooks"]["SessionEnd"][0]["hooks"][0]["command"])

    def test_uninstall_removes_only_owned_artifacts(self) -> None:
        self.make_agents()
        memory = self.home / ".local/share/mnemosyne/memory.sqlite"
        memory.parent.mkdir(parents=True)
        memory.write_bytes(b"real memory data")
        self.assert_success(self.run_installer())
        backups_before = {
            path.relative_to(self.home): path.read_bytes()
            for path in self.home.rglob("*.bak.*")
        }
        self.assert_success(self.run_installer("--uninstall"))
        self.assertFalse((self.home / ".mnemosyne-hooks").exists())
        for agent in (".claude", ".codex"):
            for skill in ("remember", "recall", "forget"):
                self.assertFalse((self.home / agent / "skills" / skill).exists())
        self.assertEqual(memory.read_bytes(), b"real memory data")
        self.assertTrue((self.bin / "mnemosyne").exists())
        config = (self.home / ".codex/config.toml").read_text()
        self.assertRegex(config, r"(?m)^hooks\s*=\s*true$")
        self.assertNotIn("mnemosyne-hooks", (self.home / ".claude/settings.json").read_text())
        self.assertNotIn("mnemosyne-hooks", (self.home / ".codex/hooks.json").read_text())
        for relative, content in backups_before.items():
            self.assertEqual((self.home / relative).read_bytes(), content)

    def test_dry_run_reports_and_changes_nothing(self) -> None:
        self.write_foreign_configs()
        before = self.tree_snapshot()
        result = self.run_installer("--dry-run")
        self.assert_success(result)
        self.assertIn("Would", result.stdout)
        self.assertEqual(self.tree_snapshot(), before)

    def test_missing_mnemosyne_fails_before_any_write(self) -> None:
        self.make_agents()
        before = self.tree_snapshot()
        env = {**self.env, "PATH": "/usr/bin:/bin"}
        result = self.run_installer(env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("mnemosyne was not found", result.stderr)
        self.assertEqual(self.tree_snapshot(), before)

    def test_absent_and_broken_claude_settings_are_repaired(self) -> None:
        (self.home / ".claude").mkdir()
        self.assert_success(self.run_installer("--claude-only"))
        created = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(set(created), {"hooks"})

        (self.home / ".claude/settings.json").write_bytes(b"{ definitely broken")
        self.assert_success(self.run_installer("--claude-only"))
        repaired = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(set(repaired), {"hooks"})
        backups = list((self.home / ".claude").glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"{ definitely broken")

    def test_agent_only_modes_do_not_touch_the_other_agent(self) -> None:
        self.write_foreign_configs()
        codex_before = {
            path.relative_to(self.home / ".codex"): path.read_bytes()
            for path in (self.home / ".codex").rglob("*")
            if path.is_file()
        }
        self.assert_success(self.run_installer("--claude-only"))
        codex_after = {
            path.relative_to(self.home / ".codex"): path.read_bytes()
            for path in (self.home / ".codex").rglob("*")
            if path.is_file()
        }
        self.assertEqual(codex_after, codex_before)

        claude_before = {
            path.relative_to(self.home / ".claude"): path.read_bytes()
            for path in (self.home / ".claude").rglob("*")
            if path.is_file()
        }
        self.assert_success(self.run_installer("--codex-only"))
        claude_after = {
            path.relative_to(self.home / ".claude"): path.read_bytes()
            for path in (self.home / ".claude").rglob("*")
            if path.is_file()
        }
        self.assertEqual(claude_after, claude_before)

    def test_codex_only_does_not_touch_pristine_claude_config(self) -> None:
        self.write_foreign_configs()
        before = self.tree_snapshot()
        self.assert_success(self.run_installer("--codex-only"))
        after = self.tree_snapshot()
        claude_before = {
            key: value for key, value in before.items()
            if key == ".claude" or key.startswith(".claude/")
        }
        claude_after = {
            key: value for key, value in after.items()
            if key == ".claude" or key.startswith(".claude/")
        }
        self.assertEqual(claude_after, claude_before)

    def test_backups_are_one_per_changed_file_per_run(self) -> None:
        self.write_foreign_configs()
        self.assert_success(self.run_installer())
        first_backups = {
            path: path.read_bytes()
            for path in self.home.rglob("*.bak.*")
        }
        claude_path = self.home / ".claude/settings.json"
        claude_data = json.loads(claude_path.read_text())
        claude_data["foreignChange"] = 1
        claude_path.write_text(json.dumps(claude_data))
        codex_path = self.home / ".codex/hooks.json"
        codex_data = json.loads(codex_path.read_text())
        codex_data["foreignChange"] = 1
        codex_path.write_text(json.dumps(codex_data))
        with (self.home / ".codex/config.toml").open("a") as stream:
            stream.write("\n# foreign change\n")

        self.assert_success(self.run_installer())
        self.assertEqual(
            len(list((self.home / ".claude").glob("settings.json.bak.*"))),
            2,
        )
        self.assertEqual(
            len(list((self.home / ".codex").glob("hooks.json.bak.*"))),
            2,
        )
        self.assertEqual(
            len(list((self.home / ".codex").glob("config.toml.bak.*"))),
            2,
        )
        for path, content in first_backups.items():
            self.assertEqual(path.read_bytes(), content)

    def test_install_copies_scripts_skills_and_preserves_existing_config(self) -> None:
        self.make_agents()
        install_root = self.home / ".mnemosyne-hooks"
        install_root.mkdir()
        config = install_root / "config.json"
        existing = b'{"openrouter_api_key":"keep-secret-placeholder"}\n'
        config.write_bytes(existing)

        self.assert_success(self.run_installer())
        self.assertEqual(config.read_bytes(), existing)
        self.assertTrue((install_root / "scripts/session_start.py").is_file())
        self.assertTrue((install_root / "scripts/lib/common.py").is_file())
        for agent in (".claude", ".codex"):
            for skill in ("remember", "recall", "forget"):
                self.assertTrue(
                    (self.home / agent / "skills" / skill / "SKILL.md").is_file()
                )

    def test_marker_does_not_match_unrelated_mnemosyne_commands(self) -> None:
        self.make_agents()
        commands = [
            'mnemosyne recall "boot" 3 --json',
            "/opt/other-mnemosyne-tool/run.sh",
        ]
        claude_groups = [
            {"hooks": [{"type": "command", "command": command}]}
            for command in commands
        ]
        (self.home / ".claude/settings.json").write_text(
            json.dumps({"hooks": {"SessionStart": claude_groups}})
        )
        codex_groups = [
            {"hooks": [{"type": "command", "command": command}]}
            for command in commands
        ]
        hooks_path = self.home / ".codex/hooks.json"
        hooks_path.write_text(json.dumps({"hooks": {"SessionStart": codex_groups}}))

        self.assert_success(self.run_installer())
        claude = json.loads(
            (self.home / ".claude/settings.json").read_text()
        )["hooks"]["SessionStart"]
        codex = json.loads(
            (self.home / ".codex/hooks.json").read_text()
        )["hooks"]["SessionStart"]
        claude_commands = [
            handler["command"] for group in claude for handler in group["hooks"]
        ]
        codex_commands = [
            handler["command"] for group in codex for handler in group["hooks"]
        ]
        for command in commands:
            self.assertIn(command, claude_commands)
            self.assertIn(command, codex_commands)

    def test_stale_trust_collision_is_replaced_with_valid_toml(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        hooks_path.write_text('{"hooks": {}}\n')
        stale_key = f"{hooks_path}:session_start:0:0"
        (self.home / ".codex/config.toml").write_text(
            f'[hooks.state."{stale_key}"]\n'
            'trusted_hash = "sha256:stale"\n'
        )

        self.assert_success(self.run_installer("--codex-only"))
        parsed = tomllib.loads((self.home / ".codex/config.toml").read_text())
        self.assertIn(stale_key, parsed["hooks"]["state"])
        self.assertNotEqual(
            parsed["hooks"]["state"][stale_key]["trusted_hash"],
            "sha256:stale",
        )

    def test_symlinked_agent_configs_remain_symlinks(self) -> None:
        self.make_agents()
        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir()
        settings_target = dotfiles / "settings.json"
        settings_target.write_text('{"hooks": {}}\n')
        config_target = dotfiles / "config.toml"
        config_target.write_text("[features]\nother = true\n")
        (self.home / ".claude/settings.json").symlink_to(settings_target)
        (self.home / ".codex/config.toml").symlink_to(config_target)

        self.assert_success(self.run_installer())
        self.assertTrue((self.home / ".claude/settings.json").is_symlink())
        self.assertTrue((self.home / ".codex/config.toml").is_symlink())
        self.assertIn("SessionStart", settings_target.read_text())
        self.assertRegex(config_target.read_text(), r"(?m)^hooks\s*=\s*true$")
        self.assertEqual(
            len(list(dotfiles.glob("settings.json.bak.*"))),
            1,
        )
        self.assertEqual(len(list(dotfiles.glob("config.toml.bak.*"))), 1)

    def test_hook_commands_quote_home_with_apostrophe(self) -> None:
        quoted_home = self.home / "quote'home"
        quoted_home.mkdir()
        (quoted_home / ".claude").mkdir()
        (quoted_home / ".codex").mkdir()
        env = {**self.env, "HOME": str(quoted_home)}
        self.assert_success(self.run_installer(env=env))
        for config_path in (
            quoted_home / ".claude/settings.json",
            quoted_home / ".codex/hooks.json",
        ):
            hooks = json.loads(config_path.read_text())["hooks"]
            for groups in hooks.values():
                for group in groups:
                    for handler in group["hooks"]:
                        if ".mnemosyne-hooks" in handler.get("command", ""):
                            parsed = shlex.split(handler["command"])
                            self.assertEqual(parsed[0], "python3")
                            self.assertTrue(Path(parsed[1]).is_absolute())

    def test_malformed_codex_hooks_fails_without_rewriting_codex_files(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        malformed = b'{"hooks":{"SessionStart":[{"hooks":[{"command":"foreign-\xe9"}]}]}}'
        hooks_path.write_bytes(malformed)
        config_path = self.home / ".codex/config.toml"
        config_path.write_bytes(b'theme = "dark"\n')

        result = self.run_installer("--codex-only")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not valid UTF-8 JSON", result.stderr)
        self.assertEqual(hooks_path.read_bytes(), malformed)
        self.assertEqual(config_path.read_bytes(), b'theme = "dark"\n')

    def test_non_utf8_codex_config_fails_without_rewriting_codex_files(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        hooks_original = b'{"hooks": {}}\n'
        hooks_path.write_bytes(hooks_original)
        config_path = self.home / ".codex/config.toml"
        config_original = b'theme = "d\xe9cor"\n'
        config_path.write_bytes(config_original)

        result = self.run_installer("--codex-only")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not valid UTF-8", result.stderr)
        self.assertEqual(hooks_path.read_bytes(), hooks_original)
        self.assertEqual(config_path.read_bytes(), config_original)

    def test_non_object_codex_hooks_fails_without_rewriting_codex_files(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        hooks_original = b'[{"foreign": "array-shaped config"}]\n'
        hooks_path.write_bytes(hooks_original)
        config_path = self.home / ".codex/config.toml"
        config_original = b'theme = "dark"\n'
        config_path.write_bytes(config_original)

        result = self.run_installer("--codex-only")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("top-level value is not an object", result.stderr)
        self.assertEqual(hooks_path.read_bytes(), hooks_original)
        self.assertEqual(config_path.read_bytes(), config_original)

    def test_foreign_state_block_hash_is_literal_byte_hash(self) -> None:
        _, _, state_block = self.write_foreign_configs()
        before = hashlib.sha256(state_block).digest()
        self.assert_success(self.run_installer())
        config = (self.home / ".codex/config.toml").read_bytes()
        start = config.index(state_block)
        self.assertEqual(hashlib.sha256(config[start:start + len(state_block)]).digest(), before)

    def test_uninstall_does_not_consume_a_table_after_owned_trust_state(self) -> None:
        (self.home / ".codex").mkdir()
        self.assert_success(self.run_installer("--codex-only"))
        late_table = b'\n[late.foreign]\nvalue = "must survive"\n'
        with (self.home / ".codex/config.toml").open("ab") as stream:
            stream.write(late_table)
        self.assert_success(self.run_installer("--uninstall", "--codex-only"))
        self.assertIn(late_table, (self.home / ".codex/config.toml").read_bytes())

    def test_managed_event_with_non_array_value_is_refused_byte_identically(
        self,
    ) -> None:
        self.make_agents()
        original = (
            b'{"hooks":{"SessionStart":{"foreignShape":"do not lose me"},'
            b'"PreToolUse":[{"hooks":[{"command":"keep-me"}]}]}}\n'
        )
        paths = [
            self.home / ".claude/settings.json",
            self.home / ".codex/hooks.json",
        ]
        for path in paths:
            path.write_bytes(original)
        config_path = self.home / ".codex/config.toml"
        config_original = b'model = "keep-me"\n'
        config_path.write_bytes(config_original)

        for flag, agent_name in (
            ("--claude-only", "Claude"),
            ("--codex-only", "Codex"),
        ):
            with self.subTest(agent=agent_name):
                result = self.run_installer(flag)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("non-array SessionStart", result.stderr)
                self.assertIn(f"no {agent_name} files were changed", result.stderr)
                for path in paths:
                    self.assertEqual(path.read_bytes(), original)
                self.assertEqual(config_path.read_bytes(), config_original)

    def test_existing_features_hooks_false_is_flipped_true(self) -> None:
        (self.home / ".codex").mkdir()
        config_path = self.home / ".codex/config.toml"
        config_path.write_text("[features]\nhooks = false # deliberate old value\n")

        self.assert_success(self.run_installer("--codex-only"))
        parsed = tomllib.loads(config_path.read_text())
        self.assertIs(parsed["features"]["hooks"], True)

    def test_moved_inline_foreign_state_preserves_disabled_flag(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        foreign = {"type": "command", "command": "foreign-inline", "timeout": 6}
        group = {"hooks": [owned, foreign]}
        hooks_path.write_text(json.dumps({
            "hooks": {"SessionStart": [group]},
        }))
        old_key = f"{hooks_path}:session_start:0:1"
        config_path = self.home / ".codex/config.toml"
        config_path.write_text(
            "[hooks.state]\n"
            f'"{old_key}" = {{ enabled = false, '
            f'trusted_hash = "{codex_hash("SessionStart", group, foreign)}" }}\n'
        )

        self.assert_success(self.run_installer("--codex-only"))
        states = tomllib.loads(config_path.read_text())["hooks"]["state"]
        new_key = f"{hooks_path}:session_start:0:0"
        self.assertNotIn(old_key, states)
        self.assertIs(states[new_key]["enabled"], False)
        self.assertEqual(
            states[new_key]["trusted_hash"],
            codex_hash("SessionStart", {"hooks": [foreign]}, foreign),
        )

    def test_moved_foreign_additional_context_limit_is_in_trust_hash(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        foreign = {
            "type": "command",
            "command": "foreign-context-limit",
            "timeout": 5,
            "additionalContextLimit": 100,
        }
        group = {"hooks": [owned, foreign]}
        hooks_path.write_text(json.dumps({"hooks": {"SessionStart": [group]}}))
        old_key = f"{hooks_path}:session_start:0:1"
        (self.home / ".codex/config.toml").write_text(
            f'[hooks.state."{old_key}"]\n'
            f'trusted_hash = "{codex_hash("SessionStart", group, foreign)}"\n'
        )

        self.assert_success(self.run_installer("--codex-only"))
        self.assert_foreign_codex_trust_is_valid()

    def test_moved_foreign_zero_timeout_is_clamped_in_trust_hash(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        foreign = {"type": "command", "command": "foreign-zero", "timeout": 0}
        group = {"hooks": [owned, foreign]}
        hooks_path.write_text(json.dumps({"hooks": {"SessionStart": [group]}}))
        old_key = f"{hooks_path}:session_start:0:1"
        (self.home / ".codex/config.toml").write_text(
            f'[hooks.state."{old_key}"]\n'
            f'trusted_hash = "{codex_hash("SessionStart", group, foreign)}"\n'
        )

        self.assert_success(self.run_installer("--codex-only"))
        self.assert_foreign_codex_trust_is_valid()

    def test_invalid_toml_is_refused_without_rewriting_codex_files(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        hooks_original = b'{"hooks":{}}\n'
        hooks_path.write_bytes(hooks_original)
        config_path = self.home / ".codex/config.toml"
        config_original = b'model = "m"\nthis is = = not toml\n'
        config_path.write_bytes(config_original)

        result = self.run_installer("--codex-only")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"Error: {config_path} is not valid TOML", result.stderr)
        self.assertEqual(hooks_path.read_bytes(), hooks_original)
        self.assertEqual(config_path.read_bytes(), config_original)

    def test_disturbed_non_command_foreign_hook_is_refused(self) -> None:
        (self.home / ".codex").mkdir()
        hooks_path = self.home / ".codex/hooks.json"
        owned = {
            "type": "command",
            "command": f"python3 {self.home}/.mnemosyne-hooks/scripts/old.py",
        }
        foreign = {"type": "prompt", "command": "summarise the session"}
        hooks_original = json.dumps({
            "hooks": {"SessionStart": [{"hooks": [owned, foreign]}]},
        }).encode()
        hooks_path.write_bytes(hooks_original)
        old_key = f"{hooks_path}:session_start:0:1"
        config_path = self.home / ".codex/config.toml"
        config_original = (
            f'[hooks.state."{old_key}"]\n'
            'trusted_hash = "sha256:foreign"\n'
        ).encode()
        config_path.write_bytes(config_original)

        result = self.run_installer("--codex-only")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("disturbed non-command", result.stderr)
        self.assertEqual(hooks_path.read_bytes(), hooks_original)
        self.assertEqual(config_path.read_bytes(), config_original)

    def test_single_agent_uninstall_keeps_shared_install_root(self) -> None:
        self.make_agents()
        self.assert_success(self.run_installer())

        self.assert_success(
            self.run_installer("--uninstall", "--codex-only")
        )
        self.assertTrue((self.home / ".mnemosyne-hooks/scripts").is_dir())
        claude = (self.home / ".claude/settings.json").read_text()
        self.assertEqual(claude.count(".mnemosyne-hooks/scripts/"), 4)
        self.assertNotIn(
            ".mnemosyne-hooks",
            (self.home / ".codex/hooks.json").read_text(),
        )

    def test_config_toml_spelling_fuzz_never_succeeds_with_invalid_output(
        self,
    ) -> None:
        spellings = {
            "expanded": lambda key: (
                f'[hooks.state."{key}"]\ntrusted_hash = "sha256:stale"\n'
            ).encode(),
            "literal-string-key": lambda key: (
                f"[hooks.state.'{key}']\ntrusted_hash = \"sha256:stale\"\n"
            ).encode(),
            "top-level-dotted": lambda key: (
                f'hooks.state."{key}".trusted_hash = "sha256:stale"\n'
            ).encode(),
            "dotted-under-hooks": lambda key: (
                f'[hooks]\nstate."{key}".trusted_hash = "sha256:stale"\n'
            ).encode(),
            "inline-table": lambda key: b'[hooks]\nstate = {}\n',
            "escaped-key": lambda key: (
                '[hooks.state."foreign\\\\\\"key\\\\\\\\part"]\n'
                'trusted_hash = "sha256:foreign"\n'
            ).encode(),
            "multiline-header-lookalike": lambda key: (
                f'[hooks.state."{key}"]\n'
                'note = """\n[not.a.header]\n"""\n'
                'trusted_hash = "sha256:stale"\n'
            ).encode(),
            "crlf": lambda key: (
                f'[hooks.state."{key}"]\r\n'
                'trusted_hash = "sha256:stale"\r\n'
            ).encode(),
            "bom": lambda key: (
                b"\xef\xbb\xbf[features]\nhooks = true\n"
            ),
        }
        for name, make_config in spellings.items():
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as directory:
                    home = Path(directory)
                    (home / ".codex").mkdir()
                    test_bin = home / "bin"
                    test_bin.mkdir()
                    stub = test_bin / "mnemosyne"
                    stub.write_text("#!/bin/sh\nexit 0\n")
                    stub.chmod(0o755)
                    hooks_path = home / ".codex/hooks.json"
                    foreign = {
                        "type": "command",
                        "command": "foreign-keepme",
                        "timeout": 3,
                    }
                    hooks_original = json.dumps({
                        "hooks": {"SessionStart": [{"hooks": [foreign]}]},
                    }).encode()
                    hooks_path.write_bytes(hooks_original)
                    colliding_key = f"{hooks_path}:session_start:1:0"
                    config_path = home / ".codex/config.toml"
                    config_original = make_config(colliding_key)
                    config_path.write_bytes(config_original)
                    env = {
                        **self.env,
                        "HOME": str(home),
                        "PATH": f"{test_bin}:/usr/bin:/bin",
                    }

                    result = self.run_installer("--codex-only", env=env)
                    if result.returncode == 0:
                        tomllib.loads(config_path.read_text(encoding="utf-8"))
                    else:
                        self.assertEqual(config_path.read_bytes(), config_original)
                        self.assertEqual(hooks_path.read_bytes(), hooks_original)


if __name__ == "__main__":
    unittest.main()
