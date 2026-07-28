"""Concurrent, atomic per-session hook state."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TextIO

import fcntl

from .common import STATE_DIR, debug_log


State = dict[str, Any]
StateUpdater = Callable[[State], State | None]


def default_state() -> State:
    return {
        "session_id": "",
        "transcript_path": "",
        "cwd": "",
        "project": "",
        "checkpoint": 0,
        "turns_since_extract": 0,
        "extraction_claim": "",
        "extraction_claimed_at": 0.0,
        "injected_ids": [],
    }


def _session_key(session_id: str) -> str:
    value = str(session_id)
    if value and all(character.isalnum() or character in "._-" for character in value):
        return value[:160]
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def state_path(
    session_id: str, state_dir: str | os.PathLike[str] | None = None
) -> Path:
    try:
        directory = Path(state_dir) if state_dir is not None else STATE_DIR
        return directory / f"{_session_key(session_id)}.json"
    except Exception:
        return STATE_DIR / "invalid-session.json"


def _normalized(value: Any, session_id: str = "") -> State:
    state = default_state()
    if isinstance(value, dict):
        state.update(value)
    for key in (
        "session_id",
        "transcript_path",
        "cwd",
        "project",
        "extraction_claim",
    ):
        state[key] = state[key] if isinstance(state.get(key), str) else ""
    if session_id:
        state["session_id"] = str(session_id)
    try:
        state["checkpoint"] = max(0, int(state.get("checkpoint", 0)))
    except (TypeError, ValueError):
        state["checkpoint"] = 0
    try:
        state["turns_since_extract"] = max(
            0, int(state.get("turns_since_extract", 0))
        )
    except (TypeError, ValueError):
        state["turns_since_extract"] = 0
    try:
        claimed_at = float(state.get("extraction_claimed_at", 0.0))
        state["extraction_claimed_at"] = (
            max(0.0, claimed_at) if math.isfinite(claimed_at) else 0.0
        )
    except (TypeError, ValueError):
        state["extraction_claimed_at"] = 0.0
    ids = state.get("injected_ids", [])
    state["injected_ids"] = (
        list(dict.fromkeys(str(item) for item in ids))
        if isinstance(ids, list)
        else []
    )
    return state


def _read_unlocked(path: Path, session_id: str = "") -> State:
    try:
        if not path.is_file():
            return _normalized({}, session_id)
        return _normalized(
            json.loads(path.read_text(encoding="utf-8")), session_id
        )
    except Exception as exc:
        debug_log(f"failed to read state {path.name}", error=exc)
        return default_state()


def _lock_path(directory: Path) -> Path:
    """Use one stable lock so deleting a session cannot orphan lock files."""
    return directory / ".state.lock"


def _write_unlocked(path: Path, state: State) -> bool:
    temporary: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(_normalized(state), output, separators=(",", ":"), sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        temporary = None
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return True
    except Exception as exc:
        debug_log(f"failed to write state {path.name}", error=exc)
        return False
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def load_state(
    session_id: str, state_dir: str | os.PathLike[str] | None = None
) -> State:
    """Load normalized state, returning defaults on any failure."""
    try:
        return _read_unlocked(state_path(session_id, state_dir), session_id)
    except Exception as exc:
        debug_log("load_state failed", error=exc)
        return default_state()


def load_state_file(path: str | os.PathLike[str]) -> State:
    """Load a state file discovered by Sweep, including its session metadata."""
    try:
        return _read_unlocked(Path(path))
    except Exception as exc:
        debug_log("load_state_file failed", error=exc)
        return default_state()


def initialize_state(
    session_id: str,
    transcript_path: str | os.PathLike[str],
    *,
    cwd: str | os.PathLike[str] = "",
    project: str = "",
    state_dir: str | os.PathLike[str] | None = None,
) -> State:
    """Persist the metadata Sweep needs to recover an abandoned session."""
    def initialize(state: State) -> State:
        state["session_id"] = str(session_id)
        state["transcript_path"] = str(transcript_path)
        state["cwd"] = str(cwd)
        state["project"] = str(project)
        return state

    try:
        updated, written = _update_state(session_id, initialize, state_dir)
        return updated if written else default_state()
    except Exception as exc:
        debug_log("initialize_state failed", error=exc)
        return default_state()


def _update_state(
    session_id: str,
    updater: StateUpdater,
    state_dir: str | os.PathLike[str] | None = None,
    *,
    preserve_mtime: bool = False,
) -> tuple[State, bool]:
    try:
        path = state_path(session_id, state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = _lock_path(path.parent)
        with lock_path.open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            previous_times: tuple[int, int] | None = None
            if preserve_mtime:
                try:
                    before = path.stat()
                    previous_times = (before.st_atime_ns, before.st_mtime_ns)
                except OSError:
                    pass
            current = _read_unlocked(path, session_id)
            try:
                replacement = updater(dict(current))
                updated = _normalized(
                    current if replacement is None else replacement, session_id
                )
            except Exception as exc:
                debug_log("state updater failed", error=exc)
                updated = current
            written = _write_unlocked(path, updated)
            if written and previous_times is not None:
                try:
                    os.utime(path, ns=previous_times)
                except OSError as exc:
                    debug_log(
                        f"failed to preserve state mtime {path.name}",
                        error=exc,
                    )
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            return updated, written
    except Exception as exc:
        debug_log("update_state failed", error=exc)
        return default_state(), False


def update_state(
    session_id: str,
    updater: StateUpdater,
    state_dir: str | os.PathLike[str] | None = None,
) -> State:
    """Run a locked read-modify-atomic-write transaction."""
    try:
        return _update_state(session_id, updater, state_dir)[0]
    except Exception as exc:
        debug_log("update_state failed", error=exc)
        return default_state()


def save_state(
    session_id: str,
    state: State,
    state_dir: str | os.PathLike[str] | None = None,
) -> bool:
    """Atomically replace session state under its stable lock file."""
    try:
        expected = _normalized(state, session_id)
        actual, written = _update_state(
            session_id, lambda _current: expected, state_dir
        )
        return written and actual == expected
    except Exception as exc:
        debug_log("save_state failed", error=exc)
        return False


def bump_turn(
    session_id: str, state_dir: str | os.PathLike[str] | None = None
) -> int:
    def bump(state: State) -> State:
        state["turns_since_extract"] = int(state.get("turns_since_extract", 0)) + 1
        return state

    try:
        updated, written = _update_state(session_id, bump, state_dir)
        return int(updated["turns_since_extract"]) if written else 0
    except Exception as exc:
        debug_log("bump_turn failed", error=exc)
        return 0


def commit_checkpoint(
    session_id: str,
    checkpoint: int,
    state_dir: str | os.PathLike[str] | None = None,
) -> bool:
    def commit(state: State) -> State:
        state["checkpoint"] = max(0, int(checkpoint))
        state["turns_since_extract"] = 0
        return state

    try:
        updated, written = _update_state(session_id, commit, state_dir)
        return written and updated["checkpoint"] == max(0, int(checkpoint))
    except Exception as exc:
        debug_log("commit_checkpoint failed", error=exc)
        return False


def claim_extraction(
    session_id: str,
    claim_id: str,
    state_dir: str | os.PathLike[str] | None = None,
    *,
    stale_after_seconds: float = 120.0,
    preserve_mtime: bool = False,
) -> State | None:
    """Atomically reserve one session Delta for one extractor.

    A timestamp lets a later hook recover a claim left by a killed process.
    The default is longer than the Stop hook's entire external budget.
    """
    claimed = False
    token = str(claim_id)
    now = time.time()

    def claim(current: State) -> State:
        nonlocal claimed
        existing = str(current.get("extraction_claim", ""))
        try:
            claimed_at = float(current.get("extraction_claimed_at", 0.0))
        except (TypeError, ValueError):
            claimed_at = 0.0
        age = max(0.0, now - claimed_at)
        try:
            stale_after_value = float(stale_after_seconds)
            stale_after = (
                max(0.0, stale_after_value)
                if math.isfinite(stale_after_value)
                else 120.0
            )
        except (TypeError, ValueError):
            stale_after = 120.0
        if existing and age < stale_after:
            return current
        current["extraction_claim"] = token
        current["extraction_claimed_at"] = now
        claimed = True
        return current

    try:
        if not token:
            return None
        updated, written = _update_state(
            session_id,
            claim,
            state_dir,
            preserve_mtime=preserve_mtime,
        )
        return updated if claimed and written else None
    except Exception as exc:
        debug_log("claim_extraction failed", error=exc)
        return None


def release_extraction(
    session_id: str,
    claim_id: str,
    state_dir: str | os.PathLike[str] | None = None,
    *,
    reset_turns: bool = False,
    preserve_mtime: bool = False,
) -> bool:
    """Release only the extraction claim owned by claim_id."""
    released = False
    token = str(claim_id)

    def release(current: State) -> State:
        nonlocal released
        if token and current.get("extraction_claim") == token:
            current["extraction_claim"] = ""
            current["extraction_claimed_at"] = 0.0
            if reset_turns:
                current["turns_since_extract"] = 0
            released = True
        return current

    try:
        _updated, written = _update_state(
            session_id,
            release,
            state_dir,
            preserve_mtime=preserve_mtime,
        )
        return written and released
    except Exception as exc:
        debug_log("release_extraction failed", error=exc)
        return False


def commit_claimed_checkpoint(
    session_id: str,
    claim_id: str,
    checkpoint: int,
    state_dir: str | os.PathLike[str] | None = None,
    *,
    preserve_mtime: bool = False,
) -> bool:
    """Commit a Checkpoint only if claim_id still owns this extraction."""
    committed = False
    token = str(claim_id)
    def commit(current: State) -> State:
        nonlocal committed
        if token and current.get("extraction_claim") == token:
            current["checkpoint"] = target
            current["turns_since_extract"] = 0
            current["extraction_claim"] = ""
            current["extraction_claimed_at"] = 0.0
            committed = True
        return current

    try:
        target = max(0, int(checkpoint))
        updated, written = _update_state(
            session_id,
            commit,
            state_dir,
            preserve_mtime=preserve_mtime,
        )
        return written and committed and updated["checkpoint"] == target
    except Exception as exc:
        debug_log("commit_claimed_checkpoint failed", error=exc)
        return False


def add_injected_ids(
    session_id: str,
    memory_ids: list[str],
    state_dir: str | os.PathLike[str] | None = None,
) -> set[str]:
    def add(state: State) -> State:
        existing = [str(item) for item in state.get("injected_ids", [])]
        state["injected_ids"] = list(
            dict.fromkeys([*existing, *(str(item) for item in memory_ids)])
        )
        return state

    try:
        updated, written = _update_state(session_id, add, state_dir)
        return set(updated["injected_ids"]) if written else set()
    except Exception as exc:
        debug_log("add_injected_ids failed", error=exc)
        return set()


def claim_injected_ids(
    session_id: str,
    memory_ids: list[str],
    state_dir: str | os.PathLike[str] | None = None,
) -> set[str]:
    """Atomically reserve ids not previously injected in this session."""
    claimed: list[str] = []

    def claim(state: State) -> State:
        existing = [str(item) for item in state.get("injected_ids", [])]
        existing_set = set(existing)
        candidates = list(
            dict.fromkeys(str(item) for item in memory_ids if str(item))
        )
        claimed.extend(
            memory_id
            for memory_id in candidates
            if memory_id not in existing_set
        )
        state["injected_ids"] = [*existing, *claimed]
        return state

    try:
        _updated, written = _update_state(session_id, claim, state_dir)
        return set(claimed) if written else set()
    except Exception as exc:
        debug_log("claim_injected_ids failed", error=exc)
        return set()


def release_injected_ids(
    session_id: str,
    memory_ids: set[str],
    state_dir: str | os.PathLike[str] | None = None,
) -> bool:
    """Release ids reserved by a hook whose context write failed."""
    released = {str(item) for item in memory_ids if str(item)}

    def release(state: State) -> State:
        state["injected_ids"] = [
            str(item)
            for item in state.get("injected_ids", [])
            if str(item) not in released
        ]
        return state

    try:
        _updated, written = _update_state(session_id, release, state_dir)
        return written
    except Exception as exc:
        debug_log("release_injected_ids failed", error=exc)
        return False


def delete_state(
    session_id: str, state_dir: str | os.PathLike[str] | None = None
) -> bool:
    """Delete a session state file under lock; missing is success."""
    try:
        return delete_state_file(state_path(session_id, state_dir))
    except Exception as exc:
        debug_log("delete_state failed", error=exc)
        return False


def delete_state_file(path: str | os.PathLike[str]) -> bool:
    """Delete an exact state file discovered by Sweep under its directory lock."""
    try:
        target = Path(path)
        if target.suffix != ".json":
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_path = _lock_path(target.parent)
        with lock_path.open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            target.unlink(missing_ok=True)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        return True
    except Exception as exc:
        debug_log("delete_state_file failed", error=exc)
        return False


@contextmanager
def claim_state_file(
    path: str | os.PathLike[str],
) -> Iterator[bool]:
    """Exclusively claim a discovered state file without waiting.

    The claim is held across Sweep extraction. A competing Sweep skips the
    file, while a failed extraction leaves the original path available for a
    later retry.
    """
    handle: TextIO | None = None
    claimed = False
    try:
        target = Path(path)
        if target.suffix == ".json":
            handle = target.open("r", encoding="utf-8")
            try:
                fcntl.flock(
                    handle.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
                claimed = True
            except BlockingIOError:
                pass
    except FileNotFoundError:
        pass
    except Exception as exc:
        debug_log("claim_state_file failed", error=exc)

    if not claimed:
        if handle is not None:
            handle.close()
        yield False
        return

    try:
        yield True
    finally:
        assert handle is not None
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def list_state_files(
    state_dir: str | os.PathLike[str] | None = None,
) -> list[Path]:
    try:
        directory = Path(state_dir) if state_dir is not None else STATE_DIR
        return sorted(directory.glob("*.json")) if directory.is_dir() else []
    except Exception as exc:
        debug_log("list_state_files failed", error=exc)
        return []
