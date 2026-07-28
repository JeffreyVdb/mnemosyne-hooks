"""Project detection helpers."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .common import debug_log


def project_name(cwd: str | os.PathLike[str] | None = None) -> str:
    """Return the git root basename, falling back to the cwd basename."""
    try:
        working_dir = Path(cwd or os.getcwd()).expanduser().resolve()
    except Exception as exc:
        debug_log("failed to resolve cwd for project detection", error=exc)
        return "unknown"

    try:
        completed = subprocess.run(
            ["git", "-C", str(working_dir), "rev-parse", "--show-toplevel"],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return Path(completed.stdout.strip()).name or working_dir.name or "unknown"
    except Exception as exc:
        debug_log("git project detection failed", error=exc)

    return working_dir.name or "unknown"
