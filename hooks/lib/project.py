"""Project detection helpers."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .common import debug_log


def _repository_name(common_dir: Path) -> str:
    """Return the project name implied by a repository's common git directory."""
    if common_dir.name == ".git":
        return common_dir.parent.name
    if common_dir.suffix == ".git":
        return common_dir.stem
    return common_dir.name


def project_name(cwd: str | os.PathLike[str] | None = None) -> str:
    """Return the git root basename, falling back to the cwd basename.

    Linked worktrees are named after their branch, not their project, so they
    resolve to the name of the repository they were created from.
    """
    try:
        working_dir = Path(cwd or os.getcwd()).expanduser().resolve()
    except Exception as exc:
        debug_log("failed to resolve cwd for project detection", error=exc)
        return "unknown"

    try:
        completed = subprocess.run(
            [
                "git",
                "-C",
                str(working_dir),
                "rev-parse",
                "--show-toplevel",
                "--git-dir",
                "--git-common-dir",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
        if completed.returncode == 0:
            lines = completed.stdout.splitlines()
            if len(lines) == 3:
                toplevel, git_dir, common_dir = (
                    # git prints paths relative to the directory it ran in.
                    (working_dir / Path(line.strip())).resolve()
                    for line in lines
                )
                if (
                    git_dir != common_dir
                    and git_dir.parent.name == "worktrees"
                    and git_dir.parent.parent == common_dir
                ):
                    name = _repository_name(common_dir)
                    if name:
                        return name
                if toplevel.name:
                    return toplevel.name
    except Exception as exc:
        debug_log("git project detection failed", error=exc)

    return working_dir.name or "unknown"
