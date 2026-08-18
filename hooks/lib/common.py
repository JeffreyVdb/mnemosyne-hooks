"""Shared configuration, input, and error-handling helpers for hooks."""

from __future__ import annotations

import functools
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Callable, TextIO, TypeVar

import fcntl


DEFAULT_CONFIG: dict[str, Any] = {
    "llm_model": "google/gemini-3.5-flash-lite",
    "llm_base_url": "https://openrouter.ai/api/v1",
    "llm_api_key": "",
    "llm_env_file": "",
    "llm_max_tokens": 512,
    "llm_disable_reasoning": False,
    "openrouter_api_key": "",
    "extract_every_n_turns": 10,
    "prompt_score_floor": 0.50,
    "session_score_floor": 0.25,
    "session_inject_max_chars": 2000,
    "prompt_inject_max_chars": 2000,
    "prompt_min_chars": 20,
    "recall_top_k": 10,
    "rerank_url": "",
    "rerank_score_floor": 0.20,
    "rerank_timeout_seconds": 1.0,
    "dedup_score": 0.50,
    "supersede": True,
    "mnemosyne_timeout_seconds": 8.0,
    "debug": False,
}

INSTALL_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = INSTALL_ROOT / "config.json"
STATE_DIR = INSTALL_ROOT / "state"
LOG_PATH = STATE_DIR / "hooks.log"
_LOG_MAX_BYTES = 1_000_000
_F = TypeVar("_F", bound=Callable[..., Any])
_LLM_ENV_KEYS = {
    "MNEMOSYNE_LLM_MODEL": "llm_model",
    "MNEMOSYNE_LLM_BASE_URL": "llm_base_url",
    "MNEMOSYNE_LLM_API_KEY": "llm_api_key",
    "MNEMOSYNE_LLM_MAX_TOKENS": "llm_max_tokens",
}


def _coerce_env(value: str, default: Any) -> Any:
    if isinstance(default, bool):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
        return default
    if isinstance(default, int):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    if isinstance(default, float):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
    return value


def _validated_config_value(value: Any, default: Any) -> Any:
    """Return a correctly typed JSON value, or the setting's default."""
    if isinstance(default, bool):
        return value if type(value) is bool else default
    if isinstance(default, int):
        return value if type(value) is int else default
    if isinstance(default, float):
        if type(value) in {int, float}:
            return float(value)
        return default
    if isinstance(default, str):
        return value if isinstance(value, str) else default
    return value if isinstance(value, type(default)) else default


def _load_llm_env_file(path: str) -> dict[str, Any]:
    """Read only Mnemosyne's OpenAI-compatible LLM settings."""
    values: dict[str, Any] = {}
    if not path.strip():
        return values
    try:
        for raw_line in Path(path).expanduser().read_text(
            encoding="utf-8"
        ).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            name = name.strip()
            if name not in _LLM_ENV_KEYS:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            config_key = _LLM_ENV_KEYS[name]
            values[config_key] = _coerce_env(
                value,
                DEFAULT_CONFIG[config_key],
            )
    except OSError:
        return {}
    return values


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load config.json, an optional LLM env file, then environment overrides.

    Invalid files and values retain defaults. An env file containing generic
    MNEMOSYNE_LLM_* values can be shared with the standalone sleep service.
    OPENROUTER_API_KEY remains a legacy override for openrouter_api_key only.
    """
    config = dict(DEFAULT_CONFIG)
    try:
        config_path = Path(path) if path is not None else CONFIG_PATH
        if config_path.is_file():
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for key, default in DEFAULT_CONFIG.items():
                    if key in loaded:
                        config[key] = _validated_config_value(loaded[key], default)

        env_file_override = os.environ.get("MNEMOSYNE_HOOKS_LLM_ENV_FILE")
        if env_file_override is not None:
            config["llm_env_file"] = env_file_override
        config.update(_load_llm_env_file(str(config["llm_env_file"])))

        for key, default in DEFAULT_CONFIG.items():
            env_value = os.environ.get(f"MNEMOSYNE_HOOKS_{key.upper()}")
            if env_value is not None:
                config[key] = _coerce_env(env_value, default)

        if os.environ.get("OPENROUTER_API_KEY"):
            config["openrouter_api_key"] = os.environ["OPENROUTER_API_KEY"]
    except Exception as exc:
        debug_log("failed to load config", error=exc, config=config)
    return config


@functools.lru_cache(maxsize=1)
def _debug_config() -> dict[str, Any]:
    """Load debug configuration once for the lifetime of a hook process."""
    return load_config()


def parse_hook_input(stream: TextIO | None = None) -> dict[str, Any]:
    """Parse a hook's stdin JSON object, returning {} for any invalid input."""
    try:
        raw = (stream or sys.stdin).read()
        if not raw.strip():
            return {}
        payload = json.loads(raw)
        return payload if isinstance(payload, dict) else {}
    except Exception as exc:
        debug_log("failed to parse hook input", error=exc)
        return {}


def _rotate_log(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size >= _LOG_MAX_BYTES:
            backup = path.with_name(f"{path.name}.1")
            os.replace(path, backup)
    except OSError:
        pass


def debug_log(
    message: str,
    *,
    error: BaseException | None = None,
    config: dict[str, Any] | None = None,
) -> None:
    """Append a debug line when debug logging is enabled; never raise."""
    try:
        effective = config if config is not None else _debug_config()
        if not effective.get("debug", False):
            return
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        lock_path = LOG_PATH.with_name(f"{LOG_PATH.name}.lock")
        with lock_path.open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            _rotate_log(LOG_PATH)
            detail = ""
            if error is not None:
                detail = f": {type(error).__name__}: {error}"
            with LOG_PATH.open("a", encoding="utf-8") as log:
                log.write(f"{message}{detail}\n")
                if error is not None:
                    traceback.print_exception(error, file=log)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    except BaseException:
        return


def exit_zero(function: _F) -> _F:
    """Decorate a hook entry point so failures can never break the agent."""
    @functools.wraps(function)
    def guarded(*args: Any, **kwargs: Any) -> int:
        try:
            function(*args, **kwargs)
        except BaseException as exc:
            debug_log(f"{function.__name__} failed", error=exc)
        return 0

    return guarded  # type: ignore[return-value]
