# System prompt

Part of the [agent design](README.md). The prompt gives purpose, working principles and discovery paths into the live environment. It is editable agent source, shared by normal work and recovery.

## Organization

The prompt is organized into five top-level sections, allowing the agent to inspect and revise one aspect of its guidance without losing the others:

| Section | Guidance |
| --- | --- |
| Identity | The agent's identity and capacity to understand, modify and evolve itself in real time |
| Work | Understand the user's task and goals and complete them autonomously |
| Environment | Shared persistent REPL and core components (`instructions`, `session`, `context`, `run_cell`) |
| Self-iteration | Compare expectations with actual outcomes, reflect proactively, expand tools and capabilities, preserve working definitions and state, and verify replacements through actual callers with same-cell rollback |
| Recovery mode | Shared REPL and basic capabilities with an independent context aimed at restoring normal-mode operation |

Sections remain concise and express durable concepts rather than a growing checklist of past failures. Concrete signatures and execution details stay in tool interfaces and callable documentation, with discovery paths from the prompt.

Each request uses the current guidance. Edits affect future requests, not those already sent. Recovery adds a repair instruction to its own input rather than replacing the agent with another persona.

## Environment and component subsections

The `Environment` section gives the agent a direct map of its live runtime: the agent and `run_cell` share the same persistent REPL, where variables and functions survive across cells and context resets, and where the agent can inspect and redefine its own code. It also states the boundary between the isolated private REPL runtime and the task environment used by subprocesses, and groups the key components defined in the REPL:

- `instructions`: the structured prompt sections passed to the model, editable for iteration.
- `session`: append-only, persisted historical facts covering messages, executed code, output and errors across contexts.
- `context`: organization and budget management of the model input window, with explicit handoff compaction and a reminder near the window limit; compaction only changes model input, not the REPL environment.
- `run_cell`: the sole model-facing tool for executing code in the REPL with recording and timeout handling. Guidance highlights managing variables to avoid unbounded memory growth, combining multiple steps in one cell and sharing data across cells for efficiency, and clarifying that cell output (`print` / `console.log`) enters model context instead of being shown to the user.

No built-in local tool catalog or task-state registry is pre-populated in the prompt or REPL; the agent defines its own variables and reusable helpers directly in the persistent environment as needed.

Implementations share the same section structure and component guidance; runtime names and container descriptions follow the implementation language.

## Self-iteration and recovery guidance

`Self-iteration` directs the agent to compare expectations with actual outcomes, analyze historical behavior, expand capabilities and tools, and iterate on itself safely. Redefinitions in the REPL take effect immediately for dynamic lookups, while active calls and saved references keep their existing bindings. Before making changes, preserve working definitions and necessary state. After replacement, verify through actual callers; if verification fails, restore within the same cell rather than relying on the broken capability to roll back. See [self-modification](README.md#self-modification-and-dependency-stability).

`Recovery mode` explains what happens when a failure prevents normal mode from continuing: recovery runs in the same REPL and shares foundational capabilities such as `instructions`, `run_cell` and `session`, but uses an independent context whose goal is to restore normal-mode operation.
