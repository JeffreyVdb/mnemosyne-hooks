#!/usr/bin/env python3
"""Silent SessionEnd Flush hook for the remaining Transcript Delta."""

from __future__ import annotations

import os
import time
from typing import Any, TextIO

try:
    from .lib import extract, state, transcript
    from .lib.common import debug_log, exit_zero, parse_hook_input
except ImportError:  # Direct execution after installation under scripts/.
    from lib import extract, state, transcript
    from lib.common import debug_log, exit_zero, parse_hook_input


HOOK_BUDGET_SECONDS = 29.0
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
    """Run Flush once for this session, then remove its state file."""
    del output  # SessionEnd has no additionalContext or plain-stdout contract.
    started = time.monotonic()
    try:
        payload = parse_hook_input(stream)
        session_id = _string_field(payload, "session_id")
        if not session_id:
            return

        path = state.state_path(session_id, state_dir)
        with state.claim_state_file(path) as claimed:
            if not claimed:
                return

            session_state = state.load_state_file(path)
            stored_session_id = _string_field(session_state, "session_id")
            transcript_path = _string_field(
                session_state,
                "transcript_path",
            ) or _string_field(payload, "transcript_path")

            # Keep the payload identity and fallback transcript path in the
            # Extraction input without mutating state outside state.py.
            extraction_state = {
                **session_state,
                "session_id": session_id,
                "transcript_path": transcript_path,
            }
            if state_dir is not None:
                extraction_state["_state_dir"] = str(state_dir)

            messages = transcript.parse_jsonl(transcript_path)
            delta, _new_checkpoint = transcript.transcript_delta(
                messages,
                extraction_state.get("checkpoint", 0),
            )
            if not delta:
                state.delete_state_file(path)
                return

            remaining = started + HOOK_BUDGET_SECONDS - time.monotonic()
            if remaining < _MIN_EXTRACTION_BUDGET_SECONDS:
                # A malformed state has no usable identity for a later Sweep;
                # discard it rather than retrying a file that nothing can clean.
                if not stored_session_id:
                    state.delete_state_file(path)
                return

            try:
                succeeded = extract.extract_session_state(
                    extraction_state,
                    caller_budget_seconds=remaining,
                )
            except Exception as exc:
                debug_log("SessionEnd Extraction seam failed", error=exc)
                succeeded = False

            # A failed Extraction keeps valid state for a future Sweep so
            # at-least-once Fact capture is preserved. An empty session_id
            # cannot be claimed by Sweep, so its orphan is deleted.
            if succeeded:
                state.delete_state_file(path)
            elif not stored_session_id:
                state.delete_state_file(path)
    finally:
        elapsed = max(0.0, time.monotonic() - started)
        debug_log(f"SessionEnd Flush total wall time: {elapsed:.3f}s")


if __name__ == "__main__":
    raise SystemExit(main())
