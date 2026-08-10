#!/usr/bin/env bash
set -euo pipefail

usage() {
    printf 'Usage: %s [--uninstall] [--claude-only|--codex-only] [--dry-run]\n' "$0" >&2
}

uninstall=0
dry_run=0
agent=both
for arg in "$@"; do
    case "$arg" in
        --uninstall) uninstall=1 ;;
        --dry-run) dry_run=1 ;;
        --claude-only)
            if [[ "$agent" == codex ]]; then usage; exit 1; fi
            agent=claude
            ;;
        --codex-only)
            if [[ "$agent" == claude ]]; then usage; exit 1; fi
            agent=codex
            ;;
        -h|--help) usage; exit 0 ;;
        *) usage; exit 1 ;;
    esac
done

if ! command -v python3 >/dev/null 2>&1; then
    printf 'Error: python3 is required to install mnemosyne-hooks.\n' >&2
    exit 1
fi
if (( ! uninstall )) && ! command -v mnemosyne >/dev/null 2>&1; then
    printf 'Error: mnemosyne was not found on PATH. Install mnemosyne first, then rerun this installer.\n' >&2
    exit 1
fi

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
install_root="${HOME}/.mnemosyne-hooks"
claude_root="${HOME}/.claude"
codex_root="${HOME}/.codex"
timestamp="$(date -u +%Y%m%d%H%M%S).$$"

do_claude=0
do_codex=0
if [[ "$agent" != codex && -d "$claude_root" ]]; then do_claude=1; fi
if [[ "$agent" != claude && -d "$codex_root" ]]; then do_codex=1; fi

if (( dry_run )); then
    if (( uninstall )); then
        printf 'Would remove mnemosyne-hooks registrations and skills'
        [[ "$agent" == both ]] && printf ', and %s' "$install_root"
        printf '.\n'
    else
        printf 'Would install scripts and config under %s.\n' "$install_root"
        (( do_claude )) && printf 'Would update Claude Code hooks and skills under %s.\n' "$claude_root"
        (( do_codex )) && printf 'Would update Codex hooks, trust state, feature flag, and skills under %s.\n' "$codex_root"
    fi
    exit 0
fi

export MNH_REPO_ROOT="$repo_root"
export MNH_INSTALL_ROOT="$install_root"
export MNH_CLAUDE_ROOT="$claude_root"
export MNH_CODEX_ROOT="$codex_root"
export MNH_TIMESTAMP="$timestamp"

if (( ! uninstall )); then
    if [[ -z "${MNEMOSYNE_HOOKS_LLM_API_KEY:-${MNEMOSYNE_LLM_API_KEY:-${OPENROUTER_API_KEY:-}}}" ]]; then
        has_config_key="$(python3 - "$install_root/config.json" <<'PY'
import json
import os
import sys
try:
    value = json.load(open(sys.argv[1], encoding="utf-8"))
    configured = isinstance(value, dict) and bool(
        value.get("llm_api_key") or value.get("openrouter_api_key")
    )
    if isinstance(value, dict) and not configured and value.get("llm_env_file"):
        path = os.path.expanduser(str(value["llm_env_file"]))
        try:
            for line in open(path, encoding="utf-8"):
                if line.startswith("MNEMOSYNE_LLM_API_KEY=") and line.split("=", 1)[1].strip():
                    configured = True
                    break
        except OSError:
            pass
    print("yes" if configured else "no")
except (OSError, ValueError):
    print("no")
PY
)"
        if [[ "$has_config_key" == no ]]; then
            printf 'Warning: no LLM API key is configured; automatic Extraction is disabled until one is set.\n' >&2
        fi
    fi

    python3 - <<'PY'
import os
import shutil
from pathlib import Path

repo = Path(os.environ["MNH_REPO_ROOT"])
root = Path(os.environ["MNH_INSTALL_ROOT"])
scripts = root / "scripts"
scripts.mkdir(parents=True, exist_ok=True)
shutil.copytree(repo / "hooks", scripts, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
config = root / "config.json"
created_config = not config.exists()
if not config.exists():
    temporary = config.with_name(f".{config.name}.tmp.{os.getpid()}")
    shutil.copyfile(repo / "config.defaults.json", temporary)
    os.replace(temporary, config)
for source in sorted((repo / "hooks").rglob("*.py")):
    print(f"Touched: {scripts / source.relative_to(repo / 'hooks')}")
if created_config:
    print(f"Touched: {config}")
PY
fi

if (( do_claude )); then
    MNH_ACTION="$([[ "$uninstall" == 1 ]] && printf uninstall || printf install)"
    export MNH_ACTION
    python3 - <<'PY'
import json
import os
import re
import shlex
from pathlib import Path

root = Path(os.environ["MNH_CLAUDE_ROOT"])
path = root / "settings.json"
action = os.environ["MNH_ACTION"]
stamp = os.environ["MNH_TIMESTAMP"]
install = Path(os.environ["MNH_INSTALL_ROOT"])
marker = re.compile(r"(?:^|[\\/])\.?mnemosyne-hooks(?:[\\/]|$)")

def owned(handler):
    return isinstance(handler, dict) and isinstance(handler.get("command"), str) and marker.search(handler["command"])

class Node:
    def __init__(self, start, end, value, children=None):
        self.start, self.end, self.value, self.children = start, end, value, children

def parse_tree(text):
    decoder = json.JSONDecoder()
    def skip(index):
        while index < len(text) and text[index].isspace():
            index += 1
        return index
    def parse(index):
        index = skip(index)
        start = index
        if text[index] == "{":
            index += 1
            children = {}
            values = {}
            index = skip(index)
            while text[index] != "}":
                key, after_key = decoder.raw_decode(text, index)
                index = skip(after_key)
                if text[index] != ":":
                    raise ValueError("missing colon")
                child, index = parse(index + 1)
                children[key] = child
                values[key] = child.value
                index = skip(index)
                if text[index] == ",":
                    index = skip(index + 1)
                elif text[index] != "}":
                    raise ValueError("missing comma")
            return Node(start, index + 1, values, children), index + 1
        if text[index] == "[":
            index += 1
            children = []
            values = []
            index = skip(index)
            while text[index] != "]":
                child, index = parse(index)
                children.append(child)
                values.append(child.value)
                index = skip(index)
                if text[index] == ",":
                    index = skip(index + 1)
                elif text[index] != "]":
                    raise ValueError("missing comma")
            return Node(start, index + 1, values, children), index + 1
        value, end = decoder.raw_decode(text, index)
        return Node(start, end, value), end
    return parse(0)[0]

def protected_registrations(text):
    records = []
    try:
        tree = parse_tree(text)
        hooks_node = tree.children.get("hooks")
        for event, event_node in hooks_node.children.items():
            if not isinstance(event_node.children, list):
                continue
            for group_node in event_node.children:
                group = group_node.value
                handlers = group.get("hooks") if isinstance(group, dict) else None
                if not isinstance(handlers, list):
                    continue
                if handlers and not any(owned(handler) for handler in handlers):
                    records.append(("group", event, group, text[group_node.start:group_node.end]))
                elif any(owned(handler) for handler in handlers):
                    handler_nodes = group_node.children["hooks"].children
                    for handler, handler_node in zip(handlers, handler_nodes):
                        if not owned(handler):
                            records.append(("handler", event, handler, text[handler_node.start:handler_node.end]))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        pass
    return records

def restore_registrations(text, records):
    if not records:
        return text
    tree = parse_tree(text)
    hooks_node = tree.children["hooks"]
    candidates = []
    for event, event_node in hooks_node.children.items():
        if not isinstance(event_node.children, list):
            continue
        for group_node in event_node.children:
            group = group_node.value
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                continue
            candidates.append(("group", event, group, group_node))
            for handler, handler_node in zip(handlers, group_node.children["hooks"].children):
                candidates.append(("handler", event, handler, handler_node))
    replacements = []
    used = set()
    for kind, event, value, raw in records:
        for index, (candidate_kind, candidate_event, candidate_value, node) in enumerate(candidates):
            overlaps = any(
                node.start < existing_end and existing_start < node.end
                for existing_start, existing_end, _ in replacements
            )
            if (
                index not in used
                and not overlaps
                and (candidate_kind, candidate_event, candidate_value) == (kind, event, value)
            ):
                used.add(index)
                replacements.append((node.start, node.end, raw))
                break
    for start, end, raw in sorted(replacements, reverse=True):
        text = text[:start] + raw + text[end:]
    return text

try:
    original = path.read_bytes()
except FileNotFoundError:
    original = None
original_text = ""
try:
    original_text = original.decode("utf-8") if original is not None else ""
    data = json.loads(original_text) if original is not None else {}
    if not isinstance(data, dict):
        data = {}
except (UnicodeDecodeError, json.JSONDecodeError):
    data = {}
protected = protected_registrations(original_text)

hooks = data.get("hooks")
if hooks is not None and not isinstance(hooks, dict):
    raise SystemExit(
        f"Error: {path} has a non-object hooks value; no Claude files were changed."
    )
if hooks is None:
    hooks = {}
    data["hooks"] = hooks

events = {
    "SessionStart": ("session_start.py", 15, False),
    "UserPromptSubmit": ("prompt_recall.py", 10, False),
    "Stop": ("stop_extract.py", 60, True),
    "SessionEnd": ("session_end.py", 30, False),
}
for event, (script, timeout, asynchronous) in events.items():
    groups = hooks.get(event)
    if groups is not None and not isinstance(groups, list):
        raise SystemExit(
            f"Error: {path} has a non-array {event} hooks value; "
            "no Claude files were changed."
        )
    if groups is None:
        groups = []
    cleaned = []
    for group in groups:
        if not isinstance(group, dict):
            cleaned.append(group)
            continue
        handlers = group.get("hooks")
        if not isinstance(handlers, list):
            cleaned.append(group)
            continue
        foreign = [handler for handler in handlers if not owned(handler)]
        if foreign:
            replacement = dict(group)
            replacement["hooks"] = foreign
            cleaned.append(replacement)
    if action == "install":
        handler = {
            "type": "command",
            "command": f"python3 {shlex.quote(str(install / 'scripts' / script))}",
            "timeout": timeout,
        }
        if asynchronous:
            handler["async"] = True
        cleaned.append({"hooks": [handler]})
    if cleaned:
        hooks[event] = cleaned
    else:
        hooks.pop(event, None)

rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
rendered = restore_registrations(rendered, protected)
try:
    verified = json.loads(rendered)
except json.JSONDecodeError as error:
    raise SystemExit(
        f"Error: generated {path} is not valid JSON ({error}); "
        "no Claude files were changed."
    )
if verified != data:
    raise SystemExit(
        f"Error: generated {path} does not preserve the intended structure; "
        "no Claude files were changed."
    )
encoded = rendered.encode()
if encoded != original:
    write_path = path.resolve() if path.is_symlink() else path
    write_path.parent.mkdir(parents=True, exist_ok=True)
    if original is not None:
        (write_path.parent / f"{write_path.name}.bak.{stamp}").write_bytes(original)
    temporary = write_path.with_name(f".{write_path.name}.tmp.{os.getpid()}")
    temporary.write_bytes(encoded)
    os.replace(temporary, write_path)
    print(f"Touched: {path}")
PY

    for skill in remember recall forget; do
        target="$claude_root/skills/$skill"
        if (( uninstall )); then
            if [[ -e "$target" ]]; then rm -rf -- "$target"; printf 'Removed: %s\n' "$target"; fi
        else
            mkdir -p -- "$target"
            cp -R -- "$repo_root/skills/$skill/." "$target/"
            printf 'Touched: %s\n' "$target/SKILL.md"
        fi
    done
fi

if (( do_codex )); then
    MNH_ACTION="$([[ "$uninstall" == 1 ]] && printf uninstall || printf install)"
    export MNH_ACTION
    python3 - <<'PY'
import hashlib
import json
import os
import re
import shlex
import tomllib
from pathlib import Path

root = Path(os.environ["MNH_CODEX_ROOT"])
hooks_path = root / "hooks.json"
config_path = root / "config.toml"
action = os.environ["MNH_ACTION"]
stamp = os.environ["MNH_TIMESTAMP"]
install = Path(os.environ["MNH_INSTALL_ROOT"])
marker = re.compile(r"(?:^|[\\/])\.?mnemosyne-hooks(?:[\\/]|$)")
event_labels = {
    "SessionStart": "session_start",
    "UserPromptSubmit": "user_prompt_submit",
    "Stop": "stop",
}

def owned(handler):
    return isinstance(handler, dict) and isinstance(handler.get("command"), str) and marker.search(handler["command"])

class Node:
    def __init__(self, start, end, value, children=None):
        self.start, self.end, self.value, self.children = start, end, value, children

def parse_tree(text):
    decoder = json.JSONDecoder()
    def skip(index):
        while index < len(text) and text[index].isspace():
            index += 1
        return index
    def parse(index):
        index = skip(index)
        start = index
        if text[index] == "{":
            index += 1
            children, values = {}, {}
            index = skip(index)
            while text[index] != "}":
                key, after_key = decoder.raw_decode(text, index)
                index = skip(after_key)
                if text[index] != ":":
                    raise ValueError("missing colon")
                child, index = parse(index + 1)
                children[key], values[key] = child, child.value
                index = skip(index)
                if text[index] == ",":
                    index = skip(index + 1)
                elif text[index] != "}":
                    raise ValueError("missing comma")
            return Node(start, index + 1, values, children), index + 1
        if text[index] == "[":
            index += 1
            children, values = [], []
            index = skip(index)
            while text[index] != "]":
                child, index = parse(index)
                children.append(child)
                values.append(child.value)
                index = skip(index)
                if text[index] == ",":
                    index = skip(index + 1)
                elif text[index] != "]":
                    raise ValueError("missing comma")
            return Node(start, index + 1, values, children), index + 1
        value, end = decoder.raw_decode(text, index)
        return Node(start, end, value), end
    return parse(0)[0]

def protected_registrations(text):
    records = []
    try:
        tree = parse_tree(text)
        hooks_node = tree.children.get("hooks")
        for event, event_node in hooks_node.children.items():
            if not isinstance(event_node.children, list):
                continue
            for group_node in event_node.children:
                group = group_node.value
                handlers = group.get("hooks") if isinstance(group, dict) else None
                if not isinstance(handlers, list):
                    continue
                if handlers and not any(owned(handler) for handler in handlers):
                    records.append(("group", event, group, text[group_node.start:group_node.end]))
                elif any(owned(handler) for handler in handlers):
                    for handler, handler_node in zip(handlers, group_node.children["hooks"].children):
                        if not owned(handler):
                            records.append(("handler", event, handler, text[handler_node.start:handler_node.end]))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        pass
    return records

def restore_registrations(text, records):
    if not records:
        return text
    tree = parse_tree(text)
    hooks_node = tree.children["hooks"]
    candidates = []
    for event, event_node in hooks_node.children.items():
        if not isinstance(event_node.children, list):
            continue
        for group_node in event_node.children:
            group = group_node.value
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                continue
            candidates.append(("group", event, group, group_node))
            for handler, handler_node in zip(handlers, group_node.children["hooks"].children):
                candidates.append(("handler", event, handler, handler_node))
    replacements, used = [], set()
    for kind, event, value, raw in records:
        for index, (candidate_kind, candidate_event, candidate_value, node) in enumerate(candidates):
            overlaps = any(
                node.start < existing_end and existing_start < node.end
                for existing_start, existing_end, _ in replacements
            )
            if (
                index not in used
                and not overlaps
                and (candidate_kind, candidate_event, candidate_value) == (kind, event, value)
            ):
                used.add(index)
                replacements.append((node.start, node.end, raw))
                break
    for start, end, raw in sorted(replacements, reverse=True):
        text = text[:start] + raw + text[end:]
    return text

def atomic(path, content, original):
    encoded = content.encode("utf-8")
    if encoded == original:
        return
    write_path = path.resolve() if path.is_symlink() else path
    write_path.parent.mkdir(parents=True, exist_ok=True)
    if original is not None:
        (write_path.parent / f"{write_path.name}.bak.{stamp}").write_bytes(original)
    temporary = write_path.with_name(f".{write_path.name}.tmp.{os.getpid()}")
    temporary.write_bytes(encoded)
    os.replace(temporary, write_path)
    print(f"Touched: {path}")

def hook_hash(event, group, handler):
    timeout = handler.get("timeout", 600)
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        timeout = 600
    timeout = max(timeout, 1)
    normalized = {
        "event_name": event_labels[event],
        "hooks": [{
            "async": handler.get("async", False) is True,
            "command": handler["command"],
            "timeout": timeout,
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
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return "sha256:" + hashlib.sha256(payload).hexdigest()

try:
    hooks_original = hooks_path.read_bytes()
except FileNotFoundError:
    hooks_original = None
hooks_original_text = ""
try:
    hooks_original_text = hooks_original.decode("utf-8") if hooks_original is not None else ""
    data = json.loads(hooks_original_text) if hooks_original is not None else {}
    if not isinstance(data, dict):
        raise ValueError("top-level value is not an object")
except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
    raise SystemExit(
        f"Error: {hooks_path} is not valid UTF-8 JSON ({error}); no Codex files were changed."
    )
protected = protected_registrations(hooks_original_text)
hooks = data.get("hooks")
if hooks is not None and not isinstance(hooks, dict):
    raise SystemExit(
        f"Error: {hooks_path} has a non-object hooks value; "
        "no Codex files were changed."
    )
if hooks is None:
    hooks = {}
    data["hooks"] = hooks

old_owned_keys = set()
for event, groups in list(hooks.items()):
    if event not in event_labels or not isinstance(groups, list):
        continue
    for group_index, group in enumerate(groups):
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            continue
        for handler_index, handler in enumerate(group["hooks"]):
            if owned(handler):
                old_owned_keys.add(f"{hooks_path}:{event_labels[event]}:{group_index}:{handler_index}")

new_entries = []
foreign_moves = []
events = {
    "SessionStart": ("session_start.py", 15),
    "UserPromptSubmit": ("prompt_recall.py", 10),
    "Stop": ("stop_extract.py", 60),
}
for event, (script, timeout) in events.items():
    groups = hooks.get(event)
    if groups is not None and not isinstance(groups, list):
        raise SystemExit(
            f"Error: {hooks_path} has a non-array {event} hooks value; "
            "no Codex files were changed."
        )
    if groups is None:
        groups = []
    last_foreign_group = -1
    for group_index, group in enumerate(groups):
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            last_foreign_group = group_index
        elif any(not owned(handler) for handler in group["hooks"]):
            last_foreign_group = group_index
    cleaned = []
    deferred = []
    for group_index, group in enumerate(groups):
        if not isinstance(group, dict):
            cleaned.append(group)
            continue
        handlers = group.get("hooks")
        if not isinstance(handlers, list):
            cleaned.append(group)
            continue
        foreign = [
            (handler_index, handler)
            for handler_index, handler in enumerate(handlers)
            if not owned(handler)
        ]
        if foreign and len(foreign) == len(handlers):
            cleaned.append(group)
        elif foreign:
            first_handler_index, first_handler = foreign[0]
            replacement = dict(group)
            replacement["hooks"] = [first_handler]
            cleaned.append(replacement)
            old_key = (
                f"{hooks_path}:{event_labels[event]}:{group_index}:"
                f"{first_handler_index}"
            )
            new_key = f"{hooks_path}:{event_labels[event]}:{group_index}:0"
            foreign_moves.append(
                (old_key, new_key, event, replacement, first_handler)
            )
            for handler_index, handler in foreign[1:]:
                singleton = dict(group)
                singleton["hooks"] = [handler]
                deferred.append((group_index, handler_index, handler, singleton))
        elif group_index <= last_foreign_group:
            replacement = dict(group)
            replacement["hooks"] = []
            cleaned.append(replacement)
    for old_group_index, handler_index, handler, singleton in deferred:
        new_group_index = len(cleaned)
        cleaned.append(singleton)
        old_key = (
            f"{hooks_path}:{event_labels[event]}:{old_group_index}:{handler_index}"
        )
        new_key = f"{hooks_path}:{event_labels[event]}:{new_group_index}:0"
        foreign_moves.append((old_key, new_key, event, singleton, handler))
    if action == "install":
        handler = {
            "type": "command",
            "command": f"python3 {shlex.quote(str(install / 'scripts' / script))}",
            "timeout": timeout,
        }
        group = {"hooks": [handler]}
        cleaned.append(group)
        index = len(cleaned) - 1
        key = f"{hooks_path}:{event_labels[event]}:{index}:0"
        new_entries.append((key, hook_hash(event, group, handler)))
    if cleaned:
        hooks[event] = cleaned
    else:
        hooks.pop(event, None)

hooks_text = restore_registrations(
    json.dumps(data, indent=2, ensure_ascii=False) + "\n",
    protected,
)
try:
    verified_hooks = json.loads(hooks_text)
except json.JSONDecodeError as error:
    raise SystemExit(
        f"Error: generated {hooks_path} is not valid JSON ({error}); "
        "no Codex files were changed."
    )
if verified_hooks != data:
    raise SystemExit(
        f"Error: generated {hooks_path} does not preserve the intended structure; "
        "no Codex files were changed."
    )

try:
    config_original = config_path.read_bytes()
except FileNotFoundError:
    config_original = None
try:
    config = config_original.decode("utf-8") if config_original is not None else ""
except UnicodeDecodeError:
    raise SystemExit(f"Error: {config_path} is not valid UTF-8; no Codex files were changed.")
try:
    parsed_config = tomllib.loads(config)
except tomllib.TOMLDecodeError as error:
    raise SystemExit(
        f"Error: {config_path} is not valid TOML ({error}); no Codex files were changed."
    )
parsed_state = parsed_config.get("hooks", {}).get("state", {})
if not isinstance(parsed_state, dict):
    raise SystemExit(
        f"Error: {config_path} has a non-table hooks.state value; "
        "no Codex files were changed."
    )
existing_state_keys = set(parsed_state)

header = re.compile(r'(?m)^\s*\[hooks\.state\."((?:[^"\\]|\\.)*)"\]\s*(?:#.*)?$')
matches = list(header.finditer(config))
all_headers = list(re.finditer(r"(?m)^\s*\[\[?.+\]\]?\s*(?:#.*)?$", config))
state_blocks = {}
for match in matches:
    try:
        key = json.loads('"' + match.group(1) + '"')
    except json.JSONDecodeError:
        continue
    end = next(
        (candidate.start() for candidate in all_headers if candidate.start() > match.start()),
        len(config),
    )
    state_blocks[key] = config[match.end():end]

# TOML also permits state entries as quoted keys containing inline tables under
# a bare [hooks.state] header. Enumerate the authoritative key set above with
# tomllib, then locate this alternate spelling only so selected entries can be
# removed without ever appending a duplicate declaration.
inline_state_spans = {}
bare_state_headers = list(
    re.finditer(r"(?m)^\s*\[hooks\.state\]\s*(?:#.*)?$", config)
)
inline_assignment = re.compile(
    r'(?m)^\s*"((?:[^"\\]|\\.)*)"\s*=\s*\{[^\n]*\}\s*(?:#.*)?(?:\n|$)'
)
for state_header in bare_state_headers:
    section_end = next(
        (
            candidate.start()
            for candidate in all_headers
            if candidate.start() > state_header.start()
        ),
        len(config),
    )
    for assignment in inline_assignment.finditer(
        config, state_header.end(), section_end
    ):
        try:
            key = json.loads('"' + assignment.group(1) + '"')
        except json.JSONDecodeError:
            continue
        if key not in existing_state_keys:
            continue
        inline_state_spans[key] = (assignment.start(), assignment.end())
        value = parsed_state.get(key)
        if key not in state_blocks and isinstance(value, dict):
            body = ""
            if isinstance(value.get("enabled"), bool):
                body += f'\nenabled = {str(value["enabled"]).lower()}\n'
            if isinstance(value.get("trusted_hash"), str):
                escaped_hash = json.dumps(
                    value["trusted_hash"], ensure_ascii=False
                )
                body += f"trusted_hash = {escaped_hash}\n"
            state_blocks[key] = body

rewritten_foreign_entries = []
for old_key, new_key, event, group, handler in foreign_moves:
    if old_key not in state_blocks:
        continue
    if handler.get("type") != "command" or not isinstance(handler.get("command"), str):
        raise SystemExit(
            "Error: cannot recompute trust for a disturbed non-command Codex hook; "
            "no Codex files were changed."
        )
    rewritten_foreign_entries.append(
        (new_key, hook_hash(event, group, handler), state_blocks[old_key])
    )

replacement_keys = {key for key, _ in new_entries}
replacement_keys.update(key for key, _, _ in rewritten_foreign_entries)
removed_keys = old_owned_keys | replacement_keys
removed_keys.update(old_key for old_key, *_ in foreign_moves)
remove_spans = []
for match in matches:
    try:
        key = json.loads('"' + match.group(1) + '"')
    except json.JSONDecodeError:
        continue
    if key in removed_keys:
        end = next(
            (candidate.start() for candidate in all_headers if candidate.start() > match.start()),
            len(config),
        )
        remove_spans.append((match.start(), end))
for key in removed_keys:
    if key in inline_state_spans:
        remove_spans.append(inline_state_spans[key])
remove_spans.sort()
for previous, current in zip(remove_spans, remove_spans[1:]):
    if previous[1] > current[0]:
        raise SystemExit(
            f"Error: overlapping hooks.state entries in {config_path}; "
            "no Codex files were changed."
        )
for start, end in reversed(remove_spans):
    config = config[:start] + config[end:]

if action == "install":
    feature_header = re.search(r"(?m)^\s*\[features\]\s*(?:#.*)?$", config)
    if feature_header:
        next_header = re.search(r"(?m)^\s*\[", config[feature_header.end():])
        section_end = feature_header.end() + (next_header.start() if next_header else len(config) - feature_header.end())
        section = config[feature_header.end():section_end]
        setting = re.search(r"(?m)^(\s*hooks\s*=\s*)(?:true|false)(\s*(?:#.*)?)$", section)
        if setting:
            section = section[:setting.start()] + setting.group(1) + "true" + setting.group(2) + section[setting.end():]
        else:
            section = section.rstrip("\n") + "\nhooks = true\n"
        config = config[:feature_header.end()] + section + config[section_end:]
    else:
        config = config.rstrip() + ("\n\n" if config.strip() else "") + "[features]\nhooks = true\n"

for key, trusted_hash, old_body in sorted(rewritten_foreign_entries):
    escaped = json.dumps(key, ensure_ascii=False)[1:-1]
    preserved_body = re.sub(
        r'(?m)^\s*trusted_hash\s*=\s*".*?"\s*(?:#.*)?\n?',
        "",
        old_body,
    ).strip("\n")
    config = config.rstrip() + f'\n\n[hooks.state."{escaped}"]\n'
    if preserved_body:
        config += preserved_body + "\n"
    config += f'trusted_hash = "{trusted_hash}"\n'

if action == "install":
    for key, trusted_hash in sorted(new_entries):
        escaped = json.dumps(key, ensure_ascii=False)[1:-1]
        config = config.rstrip() + f'\n\n[hooks.state."{escaped}"]\ntrusted_hash = "{trusted_hash}"\n'

# Guard the normalization contract with two fixed regression vectors before
# writing either Codex file. Runtime compatibility is covered separately by
# the hooks/list integration test.
regression_vectors = [
    (
        "SessionStart", {}, {
            "type": "command",
            "command": "printf 'startup\\n'",
            "timeout": 10,
        },
        "sha256:8ebcd1924140e1184f2bbc15355a4d4768433d3e2cb3cea0bad82aac29031572",
    ),
    (
        "SessionStart", {"matcher": "startup"}, {
            "type": "command",
            "command": "printf 'startup matched\\n'",
        },
        "sha256:18e7f14dd60831719398ae78d7311cb04784a7bac846b04c1c6758222c5b58da",
    ),
]
for event, group, handler, expected in regression_vectors:
    if hook_hash(event, group, handler) != expected:
        raise SystemExit("Error: Codex trusted_hash regression check failed; no Codex files were changed.")

# Write-then-verify: all textual surgery is complete, but neither Codex file has
# been written yet. Parse the generated TOML and prove its trust-key set and
# feature flag exactly match the intended structure.
intended_state_keys = (existing_state_keys - removed_keys) | replacement_keys
try:
    verified_config = tomllib.loads(config)
except tomllib.TOMLDecodeError as error:
    raise SystemExit(
        f"Error: generated {config_path} is not valid TOML ({error}); "
        "no Codex files were changed."
    )
verified_state = verified_config.get("hooks", {}).get("state", {})
if not isinstance(verified_state, dict) or set(verified_state) != intended_state_keys:
    raise SystemExit(
        f"Error: generated {config_path} has an unexpected hooks.state key set; "
        "no Codex files were changed."
    )
if action == "install" and verified_config.get("features", {}).get("hooks") is not True:
    raise SystemExit(
        f"Error: generated {config_path} did not enable features.hooks; "
        "no Codex files were changed."
    )

atomic(hooks_path, hooks_text, hooks_original)
atomic(config_path, config, config_original)
PY

    for skill in remember recall forget; do
        target="$codex_root/skills/$skill"
        if (( uninstall )); then
            if [[ -e "$target" ]]; then rm -rf -- "$target"; printf 'Removed: %s\n' "$target"; fi
        else
            mkdir -p -- "$target"
            cp -R -- "$repo_root/skills/$skill/." "$target/"
            printf 'Touched: %s\n' "$target/SKILL.md"
        fi
    done
fi

if (( uninstall )) && [[ "$agent" == both && -e "$install_root" ]]; then
    rm -rf -- "$install_root"
    printf 'Removed: %s\n' "$install_root"
fi

printf '%s complete.\n' "$([[ "$uninstall" == 1 ]] && printf Uninstall || printf Install)"
