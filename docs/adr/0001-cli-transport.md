# ADR-0001: Hooks talk to mnemosyne via its CLI, not MCP or HTTP

Status: accepted (2026-07-27)

## Context

Hooks need to store and recall memories. Candidate transports: mnemosyne's MCP server (stdio/SSE),
an HTTP API, or the `mnemosyne` CLI. Research finding: mnemosyne exposes **no HTTP write API at all**
(docs state this verbatim); its MCP server carries 37 tools; the CLI (`store`, `recall --json`,
`delete`) is the pattern mnemosyne's own `integrations/zero/` uses for shell hooks.

## Decision

All hooks and skills invoke the `mnemosyne` CLI as a subprocess. No daemon, no server, no MCP.

## Consequences

- Zero moving parts: nothing to supervise, nothing extra to uninstall. Single SQLite file stays the
  unit of backup (litestream).
- Cost: ~1.3–1.8s Python/embedding startup per invocation. Acceptable at SessionStart; forces strict
  gating on the per-prompt path. If this ever hurts, the read-only escape hatch is
  `mnemosyne-browser`'s `GET /api/search` — an additive change.
- We inherit the CLI's positional interface (`content source importance`); scope control depends on
  env (`MNEMOSYNE_DEFAULT_SCOPE`), verified in ticket 0001.
