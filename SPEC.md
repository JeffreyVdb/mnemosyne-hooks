# mnemosyne-hooks — Specification

Automatic memory for Claude Code and Codex, backed by [mnemosyne](https://github.com/mnemosyne-oss/mnemosyne).
The core consists of an install script (with uninstall mode), hook scripts, and
skills. An optional Podman Quadlet provides local cross-encoder reranking.

Vocabulary: see [CONTEXT.md](./CONTEXT.md). Terms below (Fact, Extraction, Turn Gate, Checkpoint, …) are used per that glossary.

## Goals

1. **Global memory** — user preferences follow the user into every session of every agent.
2. **History facts** — what happened in past sessions is recallable, per project.
3. **Automatic saving** — Facts are captured by hooks without the user (or agent) having to remember to save them.
4. **Trivial install/uninstall** — one script, both agents, fully reversible, never touches memory data or unrelated config.
5. **Simple on-demand access** — three Skills (remember / recall / forget) instead of mnemosyne's 37-tool MCP server.

## Non-goals

- Requiring a daemon or server. Mnemosyne access remains CLI-only; the optional
  local TEI reranker is an optimization with a lexical fallback.
- Installing or managing mnemosyne itself.
- Verbatim conversation capture (that noise anti-pattern can make most stored
  memories raw `[USER]`/`[ASSISTANT]` dumps).
- Multi-bank management. One default bank; litestream backs up one file.

## Architecture

```
~/.mnemosyne-hooks/
├── scripts/
│   ├── session_start.py     # Session Injection + Sweep
│   ├── prompt_recall.py     # gated Prompt Injection
│   ├── stop_extract.py      # Turn Gate + Extraction (async)
│   ├── session_end.py       # Flush
│   └── lib/
│       ├── common.py        # config load, hook stdin parse, logging, exit-0 guard
│       ├── mnemo.py         # subprocess wrapper around `mnemosyne store/recall/delete`
│       ├── rerank.py        # optional local TEI /rerank client
│       ├── transcript.py    # JSONL parsing, Transcript Delta, injected-block stripping
│       ├── state.py         # Checkpoints, turn counters (atomic writes + flock)
│       ├── extract.py       # OpenAI-compatible LLM call, fact validation, dedup, supersession
│       └── project.py       # Project detection (git root name, cwd fallback)
├── config.json              # user-editable settings
└── state/
    ├── <session_id>.json    # session/transcript metadata, Checkpoint, turn counter
    └── hooks.log            # rotating debug log (only when debug=true)
```

Hook Registrations point into `scripts/` by absolute path. Skills are copied into
`~/.claude/skills/<name>/` and `~/.codex/skills/<name>/` (both agents scan only those fixed paths).

All hook scripts are Python 3, stdlib only (`json`, `urllib.request`, `fcntl`, `subprocess`).
If a future need justifies a dependency, PEP 723 inline metadata + `uv run` shebang is the sanctioned
escape hatch — but the default is dep-free.

### Invariants (apply to every hook)

- **Exit 0 always.** A memory failure must never break an agent session. Errors go to the debug log.
- **Anti-feedback loop.** Any `<mnemosyne-memories>` block is stripped from transcript content before
  Extraction, and recalled content is never re-stored.
- **Idempotent state.** State writes are atomic (`tmp` + `os.replace`) under `flock`.
- **Marker discipline.** Every Hook Registration command contains the Marker `mnemosyne-hooks` (the
  install dir name in the path already satisfies this). Install/uninstall only ever add/remove
  Marker-matched entries.

## Read path

### Session Injection (`session_start.py`, event `SessionStart`, timeout 15s)

1. Sweep: for each `state/*.json` older than the current session with an unflushed Checkpoint and
   no activity for at least one hour, atomically claim it, run Extraction on its remaining Transcript
   Delta (best effort, time-boxed), then delete the state file. The one-hour inactivity gate is a
   deliberate safety deviation from sweeping every older state: it avoids racing normal parallel
   sessions, delays crash recovery until a later SessionStart after that hour, and means a live but
   idle session older than one hour can be swept and lose its Checkpoint.
2. Preferences — **enumerated, not searched**: `mnemosyne export <tmpfile>`, then keep
   `working_memory` rows with `source=preference`, `scope=global`, no `superseded_by`, and no
   expired `valid_until`. Preferences answer "how does this user work", so the set must be complete
   and stable; a query cannot deliver that. Measured on a 726-memory bank: the meta-query this
   replaces returned **0** of the **55** stored global Preferences at `top_k` 10 *and* 25, so the
   `User preferences:` section was always empty. Export costs ~1.0s, the same order as the recall it
   replaces, and is written to a private temp file because `mnemosyne export` with no argument
   writes into the data dir.
3. Recall — Project Facts: `mnemosyne recall "[project: <name>] <name>" 10 --json`. The enumeration
   and the recall run in parallel threads; each CLI call pays a ~1s fixed startup cost, so
   parallelism roughly halves SessionStart wall time.
4. Order the Preferences by project relevance, then importance, then recency: when `rerank_url` is
   configured, TEI ranks them against the current project name and hits at or above
   `rerank_score_floor` lead, at most 3 of them; every remaining slot is filled by importance, so a
   project the user holds no Preferences about still receives their standing ones. At most 8
   Preferences are injected. TEI is used for topical relevance only — it scores every Memory 0.0000
   for an abstract query such as "durable user preferences and project conventions", so it cannot
   separate durable from episodic and is never asked to.
   Keep only exact Project Tags in the recall group, prefer Mnemosyne's lexical relevance score over
   its recency-decayed combined score, apply the Score Floor, drop transcript and
   reasoning noise (`[USER]`, `[ASSISTANT]`, `<think>`, and `[MEMORIA ...]`
   prefixes), suppress content that repeats an injected Preference, suppress exact and
   near-duplicate content, and keep **at most 4 Project Facts** — Facts the extractor mislabelled
   cannot be filtered by kind, importance, or score, only bounded. Render one block and hard cap it
   at 2500 chars:

```
<mnemosyne-memories>
Relevant memories from past conversations (prioritize recent when conflicting). Only use memories that are directly useful to continue this conversation; ignore the rest:
User preferences:
- <content>            (only if any cleared the floor)
Project '<name>':
- <content>
Use /recall for deeper memory search.
</mnemosyne-memories>
```

5. Emit as `additionalContext` (JSON hookSpecificOutput on Claude Code; plain stdout also accepted at
   SessionStart). Nothing clears the floor → emit nothing.

### Prompt Injection (`prompt_recall.py`, event `UserPromptSubmit`, timeout 10s)

Gates, in order — any failure means inject nothing:

1. Prompt ≥ 20 chars and not command-like (`/`-prefixed, shell paste heuristic).
2. `mnemosyne recall "<prompt truncated to 400 chars>" 10 --json`.
3. Drop transcript/reasoning noise and near-duplicates. When `rerank_url` is
   configured, POST the candidates to TEI's `/rerank`, order by normalized
   cross-encoder score, and apply `rerank_score_floor` (default 0.20). Before
   either ranking path, reject any Memory carrying a Project Tag for a project
   other than the current one. A failed, invalid, or timed-out request falls
   back to Mnemosyne's lexical relevance, `prompt_score_floor` 0.50, and the
   80%-of-best cutoff. Keep at most 5. Every prompt re-injects its survivors —
   there is no inject-once tracking; the preamble tells the model to ignore
   what it does not need, and Extraction strips injected blocks so repeats
   never feed back into storage.
4. Cap 2000 chars.

Survivors are wrapped via `additionalContext` using the prompt-specific heading:

```
<mnemosyne-memories>
Relevant memories from past conversations (prioritize recent when conflicting). Only use memories that are directly useful to continue this conversation; ignore the rest:
- <content>
Use /recall for deeper memory search.
</mnemosyne-memories>
```

## Write path

### Turn-gated Extraction (`stop_extract.py`, event `Stop`, async on Claude Code, timeout 60s)

1. Bump the session turn counter. If `turns_since_extract < extract_every_n_turns` (default 10) → exit.
2. Compute Transcript Delta from the Checkpoint (message index into the JSONL transcript).
   Compaction detection: transcript shorter than Checkpoint → treat as fresh from index 0 (hindsight's trick).
3. Serialize the Delta compactly (role + text, tool results truncated, injected blocks stripped).
4. Supersession candidates (skipped when `supersede` is false or the Delta is empty): the same two
   sources Session Injection uses — the enumerated global Preferences and the
   `"[project: <name>] <name>"` recall — in parallel threads, filtered the same way (exact Project
   Tag; transcript and reasoning noise dropped), except that `reference` Memories stay in the window
   so an outdated one ("in public beta") can still be retired by its successor ("generally
   available") even though injection never shows it. At most 15 survive, project Facts first, as
   `(id, content)`. Failure is non-fatal: no candidates means plain extraction. The
   window deliberately equals what Session Injection surfaces, so supersession cleans up exactly the
   Memories that pollute injections; a contradicted Memory outside the top 15 is simply not citable
   (today's status quo, not a regression).
5. One OpenAI-compatible chat call (endpoint `llm_base_url`, model
   `llm_model`, key `llm_api_key`; `llm_env_file` can share Mnemosyne's
   `MNEMOSYNE_LLM_*` settings). Legacy OpenRouter settings remain a fallback.
   The prompt asks for **0–5 Facts**
   as strict JSON, with `max_tokens: 512` by default and a hard 2048 cap. A reasoning model can
   spend that entire budget thinking and return `content: null` with `finish_reason: length`;
   `llm_disable_reasoning` (default false, OpenRouter endpoints only) sends
   `reasoning: {"enabled": false}` to prevent that. It stays opt-in because other routes reject the
   switch outright — `google/gemini-3.5-flash-lite` answers HTTP 400 "Reasoning is mandatory for
   this endpoint and cannot be disabled":

```json
{"facts": [{"content": "...", "kind": "preference|decision|fact|lesson|reference",
            "scope": "global|project", "importance": 0.0, "supersedes": ["<id>"]}]}
```

   The user message closes by asking for every rule the user stated about future work first: a
   cheap extraction model otherwise reports only the topic it just researched and drops the stated
   Preference (measured 1/4 without that line, 5/5 with it).
   Candidates are appended to the user message as an `Existing memories:` block, one
   `<id>: <content>` line each, tag-neutralized like every other recalled string. The extractor is
   told to cite an id in `supersedes` only when the new Fact contradicts, reverses, or updates that
   memory — never for merely related ones, empty when uncertain. Strict mode requires every property,
   so `supersedes` is required and `[]` means "supersedes nothing"; the local parser also accepts a
   Fact with the key missing (non-strict fallback models) and defaults it to `[]`.
   Instructions to the extractor: durable only — preferences, decisions with reasons, discovered
   constraints, outcomes, and researched subject matter. `preference`, `decision`, `fact`, and
   `lesson` are the kinds Session Injection shows, so they may only describe the user, their team,
   their tools, their working style, or this project's own code, configuration, decisions, or
   process. Everything about the outside world — company and role descriptions, third-party product
   behavior, beta or release status, upstream versions, commit hashes — is a `reference`, however
   decision-like it sounds. References are still stored and still recalled per prompt; they are just
   never standing context. Anything about how the user works is a global preference even when it was
   said inside one project. No task narration, no code, no restating the prompt. Empty list is a
   good answer. `strict: true` is requested from the route but is not trusted: the hook validates the
   document shape and every Fact locally before any recall or store. Local validation enforces
   structure and safety, not semantic keyword guesses: schema-valid Facts are never discarded merely
   because they mention tests, refactors, renames, files, or call sites. Durable-vs-narration
   selection belongs to the extraction prompt.
6. Id validation: a `supersedes` id is honored only when it exact-matches an id from the candidate
   set shown to the model this run. Unknown or malformed ids are dropped (logged) and the Fact is
   kept. This is the safety boundary — the hook can only ever delete what it itself put in front of
   the model. Worst case per run: 5 Facts × 5 ids, restricted to the 15-candidate window.
7. For each Fact: dedup check — `mnemosyne recall "<content>" 1 --json`; skip if top score ≥ 0.50
   **and** the top hit's id is not in the Fact's validated `supersedes`. That exception is
   load-bearing: a replacement Fact is by construction similar to the Fact it replaces, so the plain
   gate would eat it.
   This threshold is calibrated to the real CLI's score scale: exact just-stored content was measured
   at 0.5871, tagged/untagged variants at 0.6196/0.6258, and a unique tagged/untagged live-test
   variant at 0.51856 (the previous 0.95 was unreachable).
   Store: `mnemosyne store "<[project: name] >content" <kind> <importance>` (Project Tag only when
   scope=project; global Facts stored with scope global via `MNEMOSYNE_DEFAULT_SCOPE=global` env for
   that call, since the store CLI takes source+importance positionally).
8. Supersession deletes run **after** the Fact's own successful store, best effort:
   `mnemosyne delete <id>` per validated id. A dedup-skipped or unstored Fact never executes its
   deletes — deletion is never based on content that was not persisted. A delete failure or a budget
   shortfall is logged and never blocks the Checkpoint; the old Memory surviving is today's status
   quo. Store-before-delete is deliberate: a crash in between leaves a temporary near-duplicate,
   which injection-side near-dup suppression tolerates and a later supersession still cleans up,
   whereas the reverse order can lose data. Plain delete, no history: mnemosyne's schema carries
   `superseded_by`/`valid_until` but no CLI verb sets them (sleep consolidation owns them).
9. Commit the Checkpoint **only after** all stores succeed. A transient failure re-extracts the same
   Delta after another complete Turn Gate interval (at-least-once; dedup makes that safe). Resetting
   the failed-attempt counter provides billing backoff instead of calling the LLM on every Stop.

Model bake-off (two prompts × eight transcripts, two independent runs):
`google/gemini-3.5-flash-lite` scored 8/8 on both prompts with zero malformed
responses in 32 calls, 0.7s median latency, and approximately $0.176 per 1,000
extractions. `@preset/gpt-oss-20b-cheap` was rejected for runaway generation:
four calls reached its 65,536-token cap, took 383–402 seconds, and returned
unparseable JSON; it scored 5/8 with three errors and cost approximately $3.23
per 1,000 extractions. `xiaomi/mimo-v2.5` is the cheap alternative (8/8 with
the revised prompt, approximately $0.059 per 1,000 extractions).

### Flush (`session_end.py`, event `SessionEnd`, timeout 30s)

Runs the same Extraction ignoring the Turn Gate, then deletes the session state file.
Codex nuance: Codex's SessionEnd budget is too small for an LLM call, so on Codex the Flush is not
registered; leftovers are picked up by the next Sweep. (Claude Code gets the real Flush.)

## Skills

One source in `skills/`, copied to both agents. Frontmatter format is identical (verified on both).
Each is a thin wrapper around one CLI call — the SKILL.md tells the agent exactly the command to run
and how to present results. No MCP server involved.

| Skill | Invocation | Behavior |
|---|---|---|
| `remember` | `/remember <fact>` or agent-initiated | Normalize to a Fact (add Project Tag unless clearly global), pick kind + importance, `mnemosyne store`. Confirm with the stored id. |
| `recall` | `/recall <query>` | `mnemosyne recall "<query>" 8 --json`, present as a ranked list with ids and dates, note when nothing relevant found. |
| `forget` | `/forget <description>` | `mnemosyne recall` to locate candidates, show them, `mnemosyne delete <id>` on the confirmed one. Destructive → always confirm before deleting. |

## Installer (`install.sh`)

Bash. Modes: `./install.sh [--uninstall] [--claude-only|--codex-only] [--dry-run]`.
JSON/TOML surgery is done by embedded `python3 -` heredocs (no jq dependency).

Install steps:

1. Preflight: `mnemosyne` on PATH (else print install instructions, exit 1); `python3` present;
   warn (not fail) if no `OPENROUTER_API_KEY` and no key in config — write path will be disabled until set.
2. Copy `hooks/` → `~/.mnemosyne-hooks/scripts/`; create `config.json` from defaults if absent
   (never overwrite an existing config).
3. Claude Code (if `~/.claude/` exists / not excluded):
   - Strip-then-add into `~/.claude/settings.json` `hooks`: remove Marker-matched entries, append fresh
     Registrations for SessionStart / UserPromptSubmit / Stop (`async: true`) / SessionEnd.
     Untouched: every non-Marker entry. Atomic write, `.bak.<timestamp>` backup once per run.
   - Copy skills → `~/.claude/skills/{remember,recall,forget}/`.
4. Codex (if `~/.codex/` exists / not excluded):
   - Merge into `~/.codex/hooks.json` (create if missing): same strip-then-add, events
     SessionStart / UserPromptSubmit / Stop. No SessionEnd (see Flush note).
     **Append-only ordering is mandatory** — see the trust gate below.
   - Ensure `hooks = true` under `[features]` in `~/.codex/config.toml` (append-only edit).
   - **Register the Codex hook trust gate.** Codex refuses to execute a hook whose hash is not
     registered under `[hooks.state]` in `~/.codex/config.toml`, and an unregistered hook fails
     *silently* — it simply never fires. Entries look like:

     ```toml
     [hooks.state."<hooks.json path>:<snake_case_event>:<matcher_index>:<hook_index>"]
     trusted_hash = "sha256:<hex>"
     ```

     Two consequences:

     - The key is **position-dependent**. Reordering or reindexing `hooks.json` invalidates the trust
       of *foreign* hooks, silently disabling other tools' Codex hooks. The installer must therefore
       append our Registrations after all existing ones and never renumber a surviving foreign entry;
       uninstall must likewise not shift the indices of entries it leaves behind.
     - The installer must compute and write `trusted_hash` for its own Registrations. If the hash
       cannot be produced, the installer must **detect the untrusted state and fail loudly** with an
       actionable message. Silently leaving hooks unregistered is forbidden: the failure mode is a
       write path that appears installed and never runs.
   - Copy skills → `~/.codex/skills/`.
5. Print a summary of every file touched.

Uninstall (`--uninstall`) reverses exactly that: remove Marker-matched Registrations from both agent
configs, remove the three skills from both skills dirs, delete `~/.mnemosyne-hooks/`.
Leaves alone: mnemosyne binary, memory data, `[features] hooks` flag (other tools may use it), backups.
Idempotent in both directions; running install twice upgrades in place.

## config.json (defaults)

```json
{
  "llm_model": "google/gemini-3.5-flash-lite",
  "llm_base_url": "https://openrouter.ai/api/v1",
  "llm_api_key": "",
  "llm_env_file": "",
  "llm_max_tokens": 512,
  "llm_disable_reasoning": false,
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
  "supersede": true,
  "mnemosyne_timeout_seconds": 8.0,
  "debug": false
}
```

`config.defaults.json` in the repo is the installer's template for a fresh `config.json`. It must stay
byte-equivalent in content to `hooks/lib/common.py`'s `DEFAULT_CONFIG`, which remains the runtime
source of truth; a test pins the two together so they cannot drift.

Env overrides: `MNEMOSYNE_HOOKS_<UPPER_SNAKE_KEY>`. The optional env file
loads only model, base URL, and API key. `OPENROUTER_API_KEY` remains a legacy
override for `openrouter_api_key`.
Mnemosyne wrappers also accept the caller's remaining hook budget and reserve one second of headroom;
the configured timeout is always clamped below that budget.

## Repo layout

```
mnemosyne-hooks/
├── install.sh
├── hooks/                  # sources copied to ~/.mnemosyne-hooks/scripts/
│   ├── session_start.py
│   ├── prompt_recall.py
│   ├── stop_extract.py
│   ├── session_end.py
│   └── lib/...
├── skills/
│   ├── remember/SKILL.md
│   ├── recall/SKILL.md
│   └── forget/SKILL.md
├── config.defaults.json
├── systemd/mnemosyne-rerank.container
├── SPEC.md  CONTEXT.md  README.md
├── docs/adr/
└── tickets/                # filesystem ticket tracking, see tickets/README.md
```

## Risks / open items

- **mnemosyne CLI latency** (~1.3–1.8s/call, embedding model load): acceptable at SessionStart,
  noticeable on UserPromptSubmit. Mitigation: strict gates mean most prompts skip recall entirely… but
  the recall itself still runs before gating on score. If real-world latency annoys: pre-warm at
  SessionStart, or read path via `mnemosyne-browser`'s read-only HTTP `GET /api/search` as opt-in.
- **`mnemosyne store` scope control (verified in ticket 0001)**: CLI takes
  `content source importance` positionally. The local CLI honors
  `MNEMOSYNE_DEFAULT_SCOPE=global` per invocation, confirmed by querying the stored row's `scope`
  in SQLite. Global Facts therefore use the native scope field; no content-tag fallback is needed.
- **Codex hook payload shape** is less documented than Claude Code's; `transcript_path`/`prompt` field
  names must be verified against the local Codex version during ticket 0004.
- **Existing DB noise**: injection filters drop `[USER]/[ASSISTANT]`-prefixed hits, but a one-time
  `mnemosyne hygiene clean` is recommended in the README.

## Decision log

| # | Decision | Why |
|---|---|---|
| 1 | CLI transport for Mnemosyne, no MCP | mnemosyne has no HTTP write API; CLI is its blessed integration pattern (`integrations/zero/`). Optional TEI HTTP is read-path ranking only and fails open. See ADR-0001. |
| 2 | SessionStart + gated per-prompt injection | Stable prefs at start; relevance without context pollution per prompt. |
| 3 | LLM Extraction over verbatim capture | Verbatim is the proven noise source (hermes provider). Low-cost OpenAI-compatible calls are turn-gated. See ADR-0002. |
| 4 | One bank + Project Tags | One SQLite file = litestream-friendly; cross-project recall preserved. |
| 5 | remember/recall/forget skills, no MCP | 37 MCP tools → 3 commands covering 99% of use. |
| 6 | Python3 stdlib hooks, bash installer | Same conclusion hindsight and pmb reached independently. |
| 7 | Marker strip-then-add config merge | pmb's approach: idempotent, upgrade-in-place, never clobbers foreign hooks (hindsight's shallow merge would). |
| 8 | Write-time supersession, plain delete | Stale Facts crowd the injection budgets and the reranker cannot help (an outdated decision *is* relevant). Lifecycle on the write path costs zero extra LLM calls and zero read-path latency. The model may only cite ids from the ≤15 candidates shown that run, so one misfiring run can delete at most that window — the same set Session Injection already surfaces. Kill switch: `"supersede": false`. |
| 9 | Preferences enumerated, Project Facts capped, `reference` kind | Recall answers "what matches this query", not "how does this user work": on a 726-memory bank the Preference meta-query returned 0 of 55 stored global Preferences, so the section was always empty while episodic project junk filled the budget. `mnemosyne export` enumerates them exactly for the same ~1s the recall cost. Extractor-mislabelled Facts (junk filed as `decision` with importance 1.0) survive every read-path filter, so the Project section is bounded at 4 instead. Researched subject matter is worth storing — a later prompt about that subject should recall it — so it gets its own `reference` kind that Prompt Injection serves and Session Injection skips, instead of being dropped at write time. See ticket 0011. |
