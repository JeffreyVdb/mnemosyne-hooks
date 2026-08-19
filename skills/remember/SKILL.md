---
name: remember
description: Use when the user states a preference or asks to remember a fact, decision, lesson, reference, or project constraint; normalize it into a durable Fact and store it.
---

# Remember a Fact

Turn the user's request into one distilled, durable Fact. A Fact is not a verbatim
transcript or a dump of the surrounding conversation. Choose its kind while
normalizing it: Preference, decision, lesson, Project Fact, or reference. Use a
Preference for a fact about how the user works independent of a Project; use a
Project Fact for a decision, event, or constraint tied to one Project. Use
`reference` for subject matter about the outside world — a company or role, a
third-party product's behavior, beta or release status, an upstream version or
commit — however durable it sounds. Session start shows every kind but
`reference`; a reference is still recalled per prompt and by `/recall`.

For a Project Fact, determine the Project name from the git root directory name
(or the current directory basename when there is no git root) and put the exact
`[project: <name>]` Project Tag at the beginning of the content. Store a global
Preference without a Project Tag and set global Scope for that invocation.

Choose importance deliberately:

- `0.9`–`1.0` for a durable rule, high-cost decision, or security or safety constraint.
- `0.7`–`0.8` for a recurring Preference or important Project decision.
- `0.4`–`0.6` for useful but ordinary project history or context.
- `0.2`–`0.3` for low-value or short-lived information; do not store transient chatter.

Run exactly one store command. The CLI accepts `content source importance`
positionally; in this integration, pass the selected kind as that source value.
Choose one of `preference`, `decision`, `fact`, `lesson`, or `reference`; do not add
`--scope` or `--kind` flags. For a Project Fact, run:

```sh
MNEMOSYNE_DEFAULT_SCOPE=session mnemosyne store "[project: <name>] <distilled Fact>" "<kind>" <importance>
```

For a global Preference, run:

```sh
MNEMOSYNE_DEFAULT_SCOPE=global mnemosyne store "<distilled Fact>" "<kind>" <importance>
```

Only confirm success when the command returns its stored id (`Stored: <id>`).
Report that id and the normalized Fact back to the user.
