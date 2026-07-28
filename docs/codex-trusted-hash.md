# Codex hook trust gate

## Settled preimage and runtime check

The preimage is known. Hash the **single handler being trusted**, wrapped in a one-element `hooks`
array, with the snake_case event folded in and `matcher` present only when the group has one; fill in
`timeout` (default `600`) and `async` (default `false`); sort all keys recursively; serialize as
compact UTF-8 JSON; SHA-256; prefix `sha256:`.

```json
{"event_name":"session_start","hooks":[{"async":false,"command":"…","timeout":10,"type":"command"}]}
```

Two properties were verified against the real Codex, not inferred:

- **Siblings are excluded.** A group holding two command handlers yields two *different* hashes, each
  matching this formula for that handler alone. Reshaping a group therefore does not invalidate its
  siblings' trust.
- **The `hooks.json` path is excluded.** The same handler under a completely different `CODEX_HOME`
  hashes identically.

**Codex will tell you the hash itself.** `codex app-server` exposes `hooks/list`, returning per hook:
`key`, `currentHash`, `trustStatus` (`trusted` / `untrusted` / `modified` / `managed`), `enabled`,
`displayOrder`, and `sourcePath`. Drive it over stdio against a temporary `CODEX_HOME` — never the
live one — and **hold stdin open**, or the server exits before answering:

```sh
{ printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"clientInfo":{"name":"probe","version":"0.0.1"},"capabilities":{"experimentalApi":true}}}'
  sleep 3
  printf '%s\n' '{"jsonrpc":"2.0","method":"initialized","params":{}}'
  sleep 2
  printf '%s\n' '{"jsonrpc":"2.0","id":2,"method":"hooks/list","params":{"cwds":["/tmp"]}}'
  sleep 20
} | CODEX_HOME="$TMP_CODEX_HOME" codex app-server --enable hooks 2>/dev/null
```

This is a queryable ground truth for any `hooks.json` you care to write, and it is what a test should
assert against. Two further behaviours confirmed with it: an **empty placeholder group really does
hold its `matcher_index`**, and handlers Codex *skips* (e.g. `{"type":"prompt"}`, "not supported yet")
still **consume indices** — so index arithmetic must count every handler, not only runnable ones.

Codex refuses to execute a hook whose hash is not registered in `~/.codex/config.toml`. An
unregistered hook **fails silently**: it never fires, and nothing is logged where a user would look.
This silent failure makes a runtime trust check important.

## Registration format

```toml
[hooks.state."<absolute hooks.json path>:<snake_case_event>:<matcher_index>:<hook_index>"]
trusted_hash = "sha256:<hex>"
```

Verified against Codex's generated state. Note the event name is **snake_case**
(`session_start`) in the key while `hooks.json` uses PascalCase (`SessionStart`).

The binary's embedded schema confirms `HookStateToml { enabled, trusted_hash }` — so `enabled` is
also a valid field in this table. Related internal field names (from the same string table, useful
when guessing the preimage): `eventName`, `handlerType`, `matcher`, `timeoutSec`,
`additionalContextLimit`, `sourcePath`, `displayOrder`, `isManaged`, `currentHash`, `trustStatus`,
and the values `trusted` / `untrusted`. `HookHandlerConfig` is an internally-tagged enum whose
`command` variant declares fields in this order: `command`, `commandWindows`, `timeout`, `async`,
`statusMessage`, `additionalContextLimit`, `agent`.

Inspect for yourself with:

```sh
strings ~/.codex/packages/standalone/current/bin/codex
```

## The position-dependence trap

The key embeds `<matcher_index>:<hook_index>`. Reordering or renumbering `hooks.json` therefore
invalidates the `trusted_hash` of **foreign** hooks, silently disabling those hooks.

Consequences for the installer:

- Append our Registrations **after** all existing entries. Never renumber a surviving foreign entry.
- Uninstall must not shift the indices of entries it leaves behind.
- Asserting "foreign `hooks.json` entries are byte-identical" is necessary but **not sufficient** —
  also assert every foreign `[hooks.state]` key in `config.toml` is unchanged.

## Fixed regression vectors

These public, deterministic vectors guard the known normalization contract.
The integration test separately checks generated registrations through
Codex's `hooks/list` runtime API.

### Vector 1 — no matcher, explicit timeout

```
trusted_hash = "sha256:8ebcd1924140e1184f2bbc15355a4d4768433d3e2cb3cea0bad82aac29031572"
```

Hook JSON:

```json
{
    "command": "printf 'startup\\n'",
    "timeout": 10,
    "type": "command"
}
```

### Vector 2 — matcher, default timeout

```
trusted_hash = "sha256:18e7f14dd60831719398ae78d7311cb04784a7bac846b04c1c6758222c5b58da"
```

Matcher: `"startup"`. Hook JSON:

```json
{
    "type": "command",
    "command": "printf 'startup matched\\n'"
}
```

The two differ usefully: one has a `timeout` and no `matcher`, the other has a `matcher` and no
`timeout`. Any candidate preimage must explain both.

## Already ruled out

Roughly 90 candidate preimages were tested against both hashes with **zero** matches. Do not spend
time re-testing these:

- the raw command string, with and without a trailing newline
- `command:<cmd>`, `command|<cmd>`, `<cmd>:<timeout>`, `<cmd>\0<timeout>`, `command\0<cmd>`
- `<event>:<cmd>` for both `SessionStart` and `session_start`
- `<hooks.json path>:<event>:<i>:0` alone and suffixed with the command
- `<matcher>:<cmd>`
- JSON of the hook object: compact, `', '/': '` separators, `indent=2`, `indent=4`, sorted and
  unsorted keys, with and without null-valued keys
- JSON of the enclosing matcher object (same serialization variants)
- JSON in declared struct field order (`command, commandWindows, timeout, async, statusMessage,
  additionalContextLimit, agent`)
- camelCase wire form (`eventName`, `handlerType`, `matcher`, `timeoutSec`, `command`) with
  `sessionStart` / `SessionStart` / `session_start`, and a `sourcePath`/`displayOrder` variant

None of those matched because each missed one of the two non-obvious normalizations: the explicit
`async: false`, and the `timeout` default of `600` for an absent timeout. See the settled formula at
the top of this document.

The installer keeps an inline pre-write oracle guard: if it cannot reproduce the recorded pairs, it
fails loudly and writes nothing. Keep that guard. An unverifiable hash is worse than an honest hard
failure, because the failure mode it produces is a hook that appears installed and silently never
runs.
