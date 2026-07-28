# mnemosyne-hooks

`mnemosyne-hooks` adds lightweight, automatic memory to Claude Code and Codex.
It uses the `mnemosyne` CLI and one default Mnemosyne bank—there is no daemon,
HTTP service, or MCP server to run.

The read path recalls global user preferences and facts for the current project
at session start, then makes a second, gated recall attempt for sufficiently
long prompts. The write path is deliberately conservative: a Stop hook sends
transcript deltas to OpenRouter every configured number of turns and stores
only 0–5 locally validated, durable Facts. It does not store verbatim
conversation dumps. Claude Code also gets a SessionEnd flush; Codex does not,
because its SessionEnd budget is too small for an LLM call. The next session's
stale-state sweep can recover that remaining delta.

A memory failure always exits successfully so it cannot break an agent session.

## Install

Prerequisites:

- Python 3 (`python3` must be on `PATH`).
- Mnemosyne installed separately (`mnemosyne` must be on `PATH`). This project
  does not install or manage Mnemosyne.
- An existing `~/.claude/` and/or `~/.codex/` directory for the agent(s) to be
  configured. The installer skips an agent whose home directory does not yet
  exist; it does not create those agent roots.

From the repository root—the directory containing `install.sh`—the install
one-liner is:

```sh
./install.sh
```

The installer creates or updates these paths:

- `~/.mnemosyne-hooks/scripts/`: copies the Python files from `hooks/`.
- `~/.mnemosyne-hooks/config.json`: copies `config.defaults.json` only when
  this file does not already exist; an existing config is never overwritten.
- `~/.claude/settings.json` and
  `~/.claude/skills/{remember,recall,forget}/` when `~/.claude/` exists.
- `~/.codex/hooks.json`, `~/.codex/config.toml`, and
  `~/.codex/skills/{remember,recall,forget}/` when `~/.codex/` exists.

Claude registrations cover `SessionStart`, `UserPromptSubmit`, `Stop` (async),
and `SessionEnd`. Codex registrations cover `SessionStart`, `UserPromptSubmit`,
and `Stop`; Codex also gets `hooks = true` under `[features]` and a trusted
hash under `[hooks.state]` for each installed hook. Registrations are appended
after existing Codex hooks so their position-dependent trust keys remain valid.

Install removes and re-adds only registrations whose command path contains the
`mnemosyne-hooks` install directory marker. Other hook registrations and
unrelated settings are preserved. A changed JSON/TOML config gets a
timestamped `.bak.<timestamp>` backup once per file per run; backups are
retained by uninstall.

Automatic extraction requires an OpenRouter API key. Set `OPENROUTER_API_KEY`
in the environment, or add `openrouter_api_key` to the installed config. If
neither is present, installation warns and the read path still works, but the
automatic write path is disabled until a key is supplied.

## Fresh-machine walkthrough

Follow these steps from a clean machine. They are deliberately limited to the
paths and flags implemented by `install.sh`.

1. Install Mnemosyne separately and make sure `command -v mnemosyne` succeeds.
   Make sure `command -v python3` succeeds too.
2. Put the repository on the machine and enter its root—the directory that
   contains `install.sh`. If an agent home directory is absent, start that
   agent once so its `~/.claude/` or `~/.codex/` directory exists, then return
   to this directory.
3. If automatic extraction is wanted, set `OPENROUTER_API_KEY` in the
   environment before using the hooks. Otherwise continue with read-only
   recall and add the key later to `~/.mnemosyne-hooks/config.json`.
4. Run the install one-liner: `./install.sh`.
5. Confirm that `~/.mnemosyne-hooks/scripts/` and
   `~/.mnemosyne-hooks/config.json` exist. For each existing agent root,
   confirm the corresponding settings/hooks file and the three copied
   `SKILL.md` files listed above. The installer prints a `Touched:` summary.
6. Start a new agent session. An empty or low-scoring bank can correctly
   produce no injected block. A sufficiently relevant recall is rendered as a
   `<mnemosyne-memories>` block; `/recall`, `/remember`, and `/forget` are
   available through the copied skills.
7. For automatic saving, use a durable preference, decision, constraint, or
   lesson during a session and allow the configured number of turns to reach
   the Stop gate. The extractor may correctly return no Fact for task
   narration. With Claude Code, ending the session also invokes the flush.
8. In a later session, check that the stored Fact can be found with `/recall`.
   This is an end-to-end check of the live agent, Mnemosyne, and—when saving is
   enabled—OpenRouter. Do not treat an empty result on a new bank as an error.

The installer itself does not create `~/.mnemosyne-hooks/state/`; hooks create
that directory when they first persist session state. It contains per-session
JSON state and, only when debugging is enabled, the hook log.

## Configuration

Edit `~/.mnemosyne-hooks/config.json`. The installer creates it from
`config.defaults.json` once and never overwrites it on a later install. Unknown
keys are ignored. JSON values with the wrong type fall back to their defaults.
Environment overrides use
`MNEMOSYNE_HOOKS_<UPPER_SNAKE_KEY>`; environment values are converted to the
setting's type. A non-empty `OPENROUTER_API_KEY` takes precedence over both the
config value and `MNEMOSYNE_HOOKS_OPENROUTER_API_KEY`.

The loader validates types. The “effective range” column also records clamps
made by the hooks; score floors are expected to be in the normal 0–1 score
scale, but the loader does not clamp them.

| Key | Meaning | Default | Accepted type / effective range |
| --- | --- | ---: | --- |
| `llm_model` | OpenRouter model identifier used for Fact extraction. | `"google/gemini-3.5-flash-lite"` | Non-empty string accepted as an OpenRouter model identifier; the loader does not enforce non-empty. |
| `openrouter_api_key` | OpenRouter credential for automatic Fact extraction. | `""` | Empty string or a valid OpenRouter API-key string; empty means extraction is disabled. Keep credentials out of shared files when possible. |
| `extract_every_n_turns` | Number of completed turns between Stop-hook extraction attempts. | `10` | Integer; effective minimum is `1`. |
| `prompt_score_floor` | Minimum recall score for gated per-prompt injection. | `0.50` | Number; meaningful range `0.0–1.0`; not clamped by the loader. |
| `session_score_floor` | Minimum recall score for session-start injection. | `0.35` | Number; meaningful range `0.0–1.0`; not clamped by the loader. |
| `session_inject_max_chars` | Maximum size of the session-start memory block. | `1500` | Integer; effective range `0–1500` because the hook has a hard 1500-character cap. |
| `prompt_inject_max_chars` | Maximum size of the per-prompt memory block. | `800` | Integer; effective range `0–800` because the hook has a hard 800-character cap. |
| `prompt_min_chars` | Minimum non-whitespace prompt length before recall is attempted. | `20` | Integer; effective minimum is `0`. Slash-prefixed and shell-like prompts are still skipped. |
| `recall_top_k` | Number of Mnemosyne results requested for session and prompt recall. | `5` | Integer; effective minimum is `1`. Prompt injection then keeps at most its built-in top 3. |
| `dedup_score` | Recall score at or above which a newly extracted Fact is treated as already stored. | `0.50` | Number; extraction clamps the effective value to `0.0–1.0`. |
| `mnemosyne_timeout_seconds` | Timeout for each Mnemosyne CLI call. | `8.0` | Finite number greater than `0`; effective calls are clamped to at least `0.1` seconds and below the caller budget with one second of headroom. |
| `debug` | Enables diagnostic logging. | `false` | Boolean (`true`/`false`; environment forms also accept `1/0`, `yes/no`, and `on/off`). |

The timeout is also constrained by the hook's remaining budget. A caller budget
too small to leave the required headroom means the Mnemosyne call is skipped.
The extraction request itself is separately capped by the hook's time budget.

## Uninstall

The full uninstall is:

```sh
./install.sh --uninstall
```

The supported selectors and dry-run form are:

```sh
./install.sh --uninstall --claude-only
./install.sh --uninstall --codex-only
./install.sh --uninstall --dry-run
```

`--claude-only` removes this project's Claude registrations and three Claude
skills, leaving the shared `~/.mnemosyne-hooks/` root in place. `--codex-only`
does the analogous Codex cleanup. A full uninstall removes the marker-matched
registrations, the three skills for both agents, and
`~/.mnemosyne-hooks/`. It leaves foreign registrations, config backups, the
Codex `[features] hooks` flag, the `mnemosyne` executable, and all Mnemosyne
memory data alone. `--dry-run` prints the planned operation and writes nothing;
it can be combined with an agent selector.

The memory-data guarantee is absolute: uninstall never reads, writes, moves,
or deletes the Mnemosyne database or its records. In particular, it never
touches:

```text
~/.hermes/mnemosyne/data/mnemosyne.db
```

## Backups and existing database noise

Mnemosyne uses one default SQLite bank. Back it up independently with
Litestream, using the Mnemosyne database file as the replicated source:

```text
~/.hermes/mnemosyne/data/mnemosyne.db
```

`mnemosyne-hooks` does not install or configure Litestream, and its installer
does not manage this database. Verify the restore policy and destination in
your own Litestream configuration.

If the bank predates this integration and contains noisy verbatim entries such
as `[USER]`/`[ASSISTANT]` transcript dumps, use Mnemosyne's audit-then-clean
workflow once when you are ready to clean that existing data. `audit` is a
dry-run. The JSON it prints is an object whose `candidates` member is the list
that `clean` needs; `clean` does not accept the complete audit object.

```sh
tmp_dir="$(mktemp -d)"
mnemosyne hygiene audit --all --batch-size 100 --json > "$tmp_dir/audit.json"
python3 - "$tmp_dir/audit.json" "$tmp_dir/candidates.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as source:
    audit = json.load(source)
with open(sys.argv[2], "w", encoding="utf-8") as destination:
    json.dump(audit["candidates"], destination, indent=2)
    destination.write("\n")
PY
```

Review `"$tmp_dir/candidates.json"` and remove any candidates you do not want
to process. It must remain a JSON array. Each item must include `memory_id` and
`table_name`; the audit output supplies those plus `content_preview`,
`noise_score`, `noise_reasons`, `secret_flags`, `importance`, `source`,
`timestamp`, `suggested_action`, and `content_length`.

Preview a recoverable archive operation first:

```sh
mnemosyne hygiene clean --action archive --dry-run "$tmp_dir/candidates.json"
```

`--action archive` applies archive to every candidate in the supplied file, so
check the dry-run counts before applying it. Archive sets the memory aside
without deleting it and is recoverable with:

```sh
mnemosyne hygiene clean --action archive --confirm "$tmp_dir/candidates.json"
mnemosyne hygiene restore
```

`--confirm` is the write step; it is intentionally not part of this project's
installation or uninstall process. The hooks also filter transcript-looking
entries from injection, but that filter does not replace this one-time hygiene
workflow.

## Troubleshooting

Set `"debug": true` in `~/.mnemosyne-hooks/config.json`, then reproduce the
problem. The rotating log is:

```text
~/.mnemosyne-hooks/state/hooks.log
```

The log is created only when debug logging is enabled and rotates to
`hooks.log.1` at approximately 1 MB. Look for:

- `mnemosyne ... failed`, including the CLI exit code and stderr;
- `SessionStart recall failed` or `UserPromptSubmit recall failed`;
- `OpenRouter API key missing; extraction disabled`;
- `OpenRouter extraction request failed` or `OpenRouter response validation failed`;
- `Stop extraction total wall time` and `SessionEnd Flush total wall time`.

Common cases:

- If install stops at the preflight, check `python3` and `mnemosyne` with
  `command -v`. Mnemosyne must be installed separately.
- If no hook runs for an agent, check that its root existed when install ran,
  and that its registration points under `~/.mnemosyne-hooks/scripts/`.
- If Codex is silent, inspect `~/.codex/config.toml` for `hooks = true` under
  `[features]` and trusted `[hooks.state]` entries for the registrations in
  `~/.codex/hooks.json`. Codex treats an unregistered or untrusted hook as
  inactive without a useful user-facing error.
- If the read path is silent, remember that short, slash-prefixed, shell-like,
  low-score, already-injected, and transcript-noise results are intentionally
  filtered. A new bank may simply have no relevant Memory yet.
- If extraction is silent while recall works, set the API key and check the
  configured turn gate. The extractor prefers an empty Fact list to task
  narration.

All hooks are failure-safe and should leave the agent's session usable even
when Mnemosyne, OpenRouter, or a config file is unavailable.
