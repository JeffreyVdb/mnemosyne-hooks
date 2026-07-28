# ADR-0002: Facts are LLM-extracted, never captured verbatim

Status: accepted (2026-07-27)

## Context

The write path must auto-save durable Facts. Verbatim turn storage
(`[USER] …` / `[ASSISTANT] …`) can make most memories noise and degrade recall
quality. Alternatives include regex heuristics, which are cheap but miss many
real facts, and LLM distillation.

## Decision

A turn-gated Stop hook sends the transcript delta to a small OpenRouter model
(default `google/gemini-3.5-flash-lite`) that returns 0–5 distilled Facts; only
locally schema-validated Facts are stored. Calls cap output at 2048 tokens.
Local validation is structural and safety-focused; semantic lexical filters are
not applied because task-like words also occur in durable Facts. Explicitly
rejected: verbatim capture, per-turn `claude -p` calls (quota burn), regex extraction.

## Consequences

- Memory quality depends on one extraction prompt — it must prefer emptiness over narration
  (acceptance-tested in ticket 0004).
- Requires an OpenRouter API key; without it the write path silently disables (read path unaffected).
- Cost bounded by the Turn Gate (~a few sub-cent calls per session).
- At-least-once delivery (checkpoint committed after success) uses a ≥0.50 recall
  dedup threshold calibrated against the real Mnemosyne CLI score scale.
- A failed attempt waits another complete Turn Gate interval before retrying.
- `@preset/gpt-oss-20b-cheap` was rejected after runaway generation reached the
  65,536-token route cap in 383–402 seconds and returned malformed JSON.
  `xiaomi/mimo-v2.5` is the cheaper alternative: 8/8 with the revised prompt at
  approximately $0.059 per 1,000 extractions. The selected Gemini model was 8/8
  on both prompts across two runs, with 0 malformed replies in 32 calls, 0.7s
  median latency, and approximately $0.176 per 1,000 extractions.
