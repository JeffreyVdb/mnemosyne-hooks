# mnemosyne-hooks

`mnemosyne-hooks` adds lightweight, automatic memory to Claude Code and Codex.
It uses the `mnemosyne` CLI and one default Mnemosyne bank. There is no MCP
server and no required daemon; an optional local TEI cross-encoder can improve
per-prompt ranking without making a paid or generative LLM call.

At session start the read path **enumerates** the user's global preferences —
`mnemosyne export` filtered to live `preference`/`global` rows, because a query
cannot reliably retrieve a diverse preference set out of a large bank — orders
them by project relevance (TEI, when configured), importance, and recency, and
injects at most 8. It recalls facts for the current project alongside them and
injects at most 4, skipping `reference` memories — researched subject matter is
stored on purpose so a later prompt about that subject recalls it, but it is
not standing context. It then makes a second, gated recall attempt for sufficiently
long prompts. When configured, the local TEI service reranks those candidates
against the prompt and drops hits below its relevance floor. If TEI is disabled
or unavailable, the hook falls back to Mnemosyne's lexical relevance score and
an 80%-of-best cutoff. The write path is deliberately conservative: a Stop hook sends
transcript deltas to a configured OpenAI-compatible chat endpoint every configured number of turns and stores
only 0–5 locally validated, durable Facts. It does not store verbatim
conversation dumps. That same call is shown the memories session start would
inject, with their ids, so a Fact that reverses an earlier decision can retire
it: the replacement is stored first, then the cited memories are deleted, and
only ids shown in that run can ever be deleted. Set `"supersede": false` to
turn that off. Claude Code also gets a SessionEnd flush; Codex does not,
because its SessionEnd budget is too small for an LLM call. The next session's
stale-state sweep can recover that remaining delta.

A memory failure always exits successfully so it cannot break an agent session.

## Tests

```sh
uv run --with pytest python -m pytest tests/ -q
```

`tests/test_e2e_injection.py` runs the hooks against a throwaway Mnemosyne bank
(`MNEMOSYNE_DATA_DIR` + `MNEMOSYNE_BANK`), never the user's own. Its extraction
half spends real tokens and only runs with `MNEMOSYNE_HOOKS_E2E=1` and a
configured endpoint; set `MNEMOSYNE_HOOKS_RERANK_URL` to also cover TEI
ordering of Preferences.

## Install

Prerequisites:

- Python 3 (`python3` must be on `PATH`).
- Mnemosyne installed separately (`mnemosyne` must be on `PATH`). This project
  does not install or manage Mnemosyne. For fully local semantic recall, install
  the embeddings extra rather than the lexical-only base package:

  ```sh
  uv tool install 'mnemosyne-memory[embeddings]==3.15.1'
  ```

  This adds in-process `fastembed` and `sqlite-vec`; it does not add a daemon or
  paid model call. The base package still works, but may fall back to lexical
  recall whose scores are usually below this project's default injection floors.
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

Automatic extraction requires an OpenAI-compatible endpoint, model, and API
key. Configure `llm_base_url`, `llm_model`, and `llm_api_key`, or point
`llm_env_file` at a mode-0600 file containing the corresponding
`MNEMOSYNE_LLM_*` variables. The latter can be shared with Mnemosyne Sleep.
The legacy OpenRouter defaults and `openrouter_api_key` remain supported. With
no key, installation warns and only automatic extraction is disabled.

### Optional local TEI reranker

The repository includes `systemd/mnemosyne-rerank.container`, a rootful Podman
Quadlet pinned to TEI 1.8 and `cross-encoder/ms-marco-MiniLM-L-6-v2`. It listens
only on `127.0.0.1:8082` and reuses the model cache at
`/var/lib/hindsight/tei/rerank`. Install it separately from the agent hooks:

```sh
sudo install -m 0644 systemd/mnemosyne-rerank.container /etc/containers/systemd/
sudo systemctl daemon-reload
sudo systemctl start mnemosyne-rerank.service
```

Then set these values in `~/.mnemosyne-hooks/config.json`:

```json
{
  "rerank_url": "http://127.0.0.1:8082/rerank",
  "rerank_score_floor": 0.20,
  "rerank_timeout_seconds": 1.0
}
```

The service used about 1.3 GB peak RAM in a local measurement. A failure or
timeout is silent and uses the lexical fallback, so agent prompting is never
dependent on the service.

### Optional daily Sleep

Sleep consolidates working memories older than half Mnemosyne's working-memory
TTL (84 hours with the default 168-hour TTL), marks the originals as processed,
and never pays to summarize the same rows again. Install and enable the user
timer with:

```sh
install -Dm0644 systemd/user/mnemosyne-sleep.service ~/.config/systemd/user/mnemosyne-sleep.service
install -Dm0644 systemd/user/mnemosyne-sleep.timer ~/.config/systemd/user/mnemosyne-sleep.timer
systemctl --user daemon-reload
systemctl --user enable --now mnemosyne-sleep.timer
```

The service reads `~/.config/mnemosyne/llm.env` and runs
`mnemosyne sleep --all-sessions` daily at 12:30. For cost-sensitive operation,
set `MNEMOSYNE_LLM_MAX_TOKENS=512`, a hard budget on the provider key, and
`MNEMOSYNE_SLEEP_MODEL_REFRESH_ENABLED=false` to avoid the optional second LLM
pass for canonical-model proposals.

## Fresh-machine walkthrough

Follow these steps from a clean machine. They are deliberately limited to the
paths and flags implemented by `install.sh`.

1. Install Mnemosyne separately and make sure `command -v mnemosyne` succeeds.
   Make sure `command -v python3` succeeds too.
2. Put the repository on the machine and enter its root—the directory that
   contains `install.sh`. If an agent home directory is absent, start that
   agent once so its `~/.claude/` or `~/.codex/` directory exists, then return
   to this directory.
3. If automatic extraction is wanted, configure the OpenAI-compatible LLM
   settings described above. Otherwise continue with read-only recall and add
   the key later.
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
   enabled—the configured LLM endpoint. Do not treat an empty result on a new
   bank as an error.

The installer itself does not create `~/.mnemosyne-hooks/state/`; hooks create
that directory when they first persist session state. It contains per-session
JSON state and, only when debugging is enabled, the hook log.

## Configuration

Edit `~/.mnemosyne-hooks/config.json`. The installer creates it from
`config.defaults.json` once and never overwrites it on a later install. Unknown
keys are ignored. JSON values with the wrong type fall back to their defaults.
Environment overrides use
`MNEMOSYNE_HOOKS_<UPPER_SNAKE_KEY>`; environment values are converted to the
setting's type. The optional `llm_env_file` supplies only
`MNEMOSYNE_LLM_MODEL`, `MNEMOSYNE_LLM_BASE_URL`,
`MNEMOSYNE_LLM_API_KEY`, and `MNEMOSYNE_LLM_MAX_TOKENS`; explicit
`MNEMOSYNE_HOOKS_*` overrides still win.
`OPENROUTER_API_KEY` is retained as a legacy override for
`openrouter_api_key`.

The loader validates types. The “effective range” column also records clamps
made by the hooks; score floors are expected to be in the normal 0–1 score
scale, but the loader does not clamp them.

| Key | Meaning | Default | Accepted type / effective range |
| --- | --- | ---: | --- |
| `llm_model` | Model identifier used for Fact extraction. | `"google/gemini-3.5-flash-lite"` | String accepted by the configured endpoint; the loader does not enforce non-empty. |
| `llm_base_url` | OpenAI-compatible API root; `/chat/completions` is appended. | `"https://openrouter.ai/api/v1"` | Non-empty URL string. A full `/chat/completions` URL is also accepted. |
| `llm_api_key` | Preferred generic credential for automatic Fact extraction. | `""` | Empty string or API-key string. Prefer `llm_env_file` over shared JSON. |
| `llm_env_file` | Optional shared Mnemosyne environment file. | `""` | Path string; `~` is expanded. Only the documented `MNEMOSYNE_LLM_*` values are read. |
| `llm_max_tokens` | Maximum output tokens for automatic Fact extraction. | `512` | Integer; effective range `1–2048`. The env-file form is `MNEMOSYNE_LLM_MAX_TOKENS`. |
| `llm_disable_reasoning` | Sends OpenRouter's `reasoning: {"enabled": false}` with the extraction call. Needed for reasoning models that otherwise spend the whole token budget thinking and return no content. | `false` | Boolean. Only sent to `openrouter.ai` endpoints, and only for models that allow disabling reasoning — those that do not reject the request with HTTP 400. |
| `openrouter_api_key` | Legacy OpenRouter credential, used only when `llm_api_key` is empty. | `""` | Empty string or OpenRouter API-key string. |
| `extract_every_n_turns` | Number of completed turns between Stop-hook extraction attempts. | `10` | Integer; effective minimum is `1`. |
| `prompt_score_floor` | Minimum recall score for gated per-prompt injection when TEI is disabled or unavailable. | `0.50` | Number; meaningful range `0.0–1.0`; not clamped by the loader. |
| `session_score_floor` | Minimum recall score for session-start injection. | `0.25` | Number; meaningful range `0.0–1.0`; not clamped by the loader. |
| `session_inject_max_chars` | Maximum size of the session-start memory block. | `2000` | Integer; effective range `0–2500` because the hook has a hard 2500-character cap. |
| `prompt_inject_max_chars` | Maximum size of the per-prompt memory block. | `2000` | Integer; effective range `0–2000` because the hook has a hard 2000-character cap. |
| `prompt_min_chars` | Minimum non-whitespace prompt length before recall is attempted. | `20` | Integer; effective minimum is `0`. Slash-prefixed and shell-like prompts are still skipped. |
| `recall_top_k` | Number of Mnemosyne candidates requested before local filtering and reranking. | `10` | Integer; effective minimum is `1`. Prompt injection then keeps at most its built-in top 5. |
| `rerank_url` | Optional TEI `/rerank` endpoint used for per-prompt candidates. | `""` | String; empty disables TEI. Prefer a loopback URL because recalled memory content is sent to this endpoint. |
| `rerank_score_floor` | Minimum normalized TEI score for per-prompt injection. | `0.20` | Number; meaningful range `0.0–1.0`; used only after a successful TEI response. The default favors precision; use `/recall` for broad searches. |
| `rerank_timeout_seconds` | HTTP timeout for the optional TEI request. | `1.0` | Finite positive number; also capped by the prompt hook's remaining wall-time budget. |
| `dedup_score` | Recall score at or above which a newly extracted Fact is treated as already stored. | `0.50` | Number; extraction clamps the effective value to `0.0–1.0`. |
| `supersede` | Lets extraction retire Memories a new Fact contradicts: the extraction call is shown the same memories session start would inject (at most 15, with ids), and any id the model cites is deleted after the replacement Fact is stored. Only ids shown in that run can ever be deleted. | `true` | Boolean. Set to `false` to disable candidate recall and all deletes. |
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
- `LLM API key missing; extraction disabled`;
- `LLM extraction request failed` or `LLM response validation failed`;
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
  low-score and transcript-noise results are intentionally
  filtered. A new bank may simply have no relevant Memory yet.
- If extraction is silent while recall works, set the API key and check the
  configured turn gate. The extractor prefers an empty Fact list to task
  narration.

All hooks are failure-safe and should leave the agent's session usable even
when Mnemosyne, the configured LLM endpoint, or a config file is unavailable.
