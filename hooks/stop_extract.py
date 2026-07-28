#!/usr/bin/env python3
"""Turn-gated, silent Stop hook for durable Fact extraction."""

from __future__ import annotations

import os
import sys
import time
from typing import Any, TextIO

try:
    from .lib import extract, state
    from .lib.common import debug_log, exit_zero, load_config, parse_hook_input
    from .lib.project import project_name
except ImportError:  # Direct execution after installation under scripts/.
    from lib import extract, state
    from lib.common import debug_log, exit_zero, load_config, parse_hook_input
    from lib.project import project_name


HOOK_BUDGET_SECONDS = 59.0
_MIN_EXTRACTION_BUDGET_SECONDS = 2.1


def _string_field(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    return value if isinstance(value, str) else ""


@exit_zero
def main(
    stream: TextIO | None = None,
    output: TextIO | None = None,
    *,
    state_dir: str | os.PathLike[str] | None = None,
) -> None:
    """Bump the Turn counter and extract at the configured gate."""
    del output  # Stop has no plain-stdout output contract.
    started = time.monotonic()
    config: dict[str, Any] | None = None
    try:
        payload = parse_hook_input(stream)
        session_id = _string_field(payload, "session_id")
        transcript_path = _string_field(payload, "transcript_path")
        if not session_id or not transcript_path:
            return

        config = load_config()
        cwd = _string_field(payload, "cwd") or os.getcwd()
        current_project = project_name(cwd)
        initialized = state.initialize_state(
            session_id,
            transcript_path,
            cwd=cwd,
            project=current_project,
            state_dir=state_dir,
        )
        if initialized.get("session_id") != session_id:
            return

        turns = state.bump_turn(session_id, state_dir)
        try:
            gate = max(1, int(config.get("extract_every_n_turns", 10)))
        except (TypeError, ValueError):
            gate = 10
        if turns < gate:
            return

        remaining = started + HOOK_BUDGET_SECONDS - time.monotonic()
        if remaining < _MIN_EXTRACTION_BUDGET_SECONDS:
            return
        session_state = state.load_state(session_id, state_dir)
        if state_dir is not None:
            session_state["_state_dir"] = str(state_dir)
        extract.extract_session_state(
            session_state,
            caller_budget_seconds=remaining,
        )
    finally:
        elapsed = max(0.0, time.monotonic() - started)
        debug_log(
            f"Stop extraction total wall time: {elapsed:.3f}s",
            config=config,
        )


if __name__ == "__main__":
    raise SystemExit(main())
