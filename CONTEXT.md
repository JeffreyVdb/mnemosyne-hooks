# Context: mnemosyne-hooks

Glossary of terms for this project. Terms are canonical — use them exactly as defined here in code, docs, and tickets.

## Terms

**Memory** — A single record stored in mnemosyne. Has content, importance, scope, and a source. Not every conversation line is a Memory; only Facts become Memories.

**Fact** — A distilled, durable statement worth remembering across sessions (a preference, decision, lesson, or piece of project history). Facts are what Extraction produces. The opposite of a verbatim transcript dump.

**Preference** — A Fact about how the user likes to work, independent of any project. Always global Scope.

**Project Fact** — A Fact tied to one Project (a decision made, a thing that happened, a constraint discovered). Carries a Project Tag.

**Project** — The unit of work scoping, identified by the git root directory name (fallback: cwd basename).

**Project Tag** — The `[project: <name>]` prefix on a Project Fact's content that ties it to a Project.

**Bank** — mnemosyne's unit of physical storage (one SQLite file). This project uses exactly one: the default bank.

**Scope** — mnemosyne's per-memory visibility field. `global` = visible to all sessions (Preferences); everything else is treated as project-level here.

**Injection** — Placing recalled Memories into an agent's context via a hook, invisible to the user's prompt. Happens at session start and (gated) per prompt.

**Session Injection** — The Injection at session start: Preferences plus Project Facts for the current Project.

**Prompt Injection** — The gated per-prompt Injection: only Memories strongly relevant to the submitted prompt, or nothing.

**Score Floor** — The minimum recall relevance score a Memory must reach to be injected. Below the floor, silence.

**Extraction** — Turning a Transcript Delta into 0–5 Facts using a small LLM. The only way Facts are auto-saved.

**Turn** — One user prompt plus the agent's full response to it.

**Turn Gate** — The rule that Extraction runs only once every N Turns, not on every Turn.

**Transcript Delta** — The portion of a session transcript not yet covered by a committed Checkpoint. The input to Extraction.

**Checkpoint** — The persisted marker of how much of a session's transcript has been successfully extracted. Committed only after Extraction and storage succeed.

**Flush** — A forced Extraction of the remaining Transcript Delta regardless of the Turn Gate (at session end).

**Sweep** — Detecting Checkpoints left behind by sessions that ended without a Flush (crash, kill) and extracting their remaining Transcript Delta.

**Agent** — A supported coding assistant: Claude Code or Codex.

**Hook Registration** — The entry in an Agent's config (`~/.claude/settings.json`, `~/.codex/hooks.json`) that points at one of our hook scripts.

**Marker** — The identifying substring in a Hook Registration's command that marks it as ours, so install/uninstall touch only our entries.

**Skill** — A user-invocable instruction file (`SKILL.md`) installed into an Agent's skills directory. This project ships three: remember, recall, forget.
