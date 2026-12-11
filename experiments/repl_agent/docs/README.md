# Design overview

This directory is the language-independent design of REPL Agent. Implementations in each language are written and checked against it, without relying on existing code. Setup and usage are in the [project README](../README.md); maintenance rules are in [AGENTS.md](../AGENTS.md).

## Core design

- **The agent runs in a persistent REPL.** The complete agent code runs as the first cell; later cells share its namespace and process.
- **The model has one tool: execute code in the REPL.** Files, network, subprocesses and every other capability are used through code.
- **The agent modifies itself by redefining its own code.** Changes take effect for subsequent calls immediately.
- **Errors enter recovery mode.** Recovery mode fixes the problem in the same REPL with separate model input, then continues the original task.

## Documents

- [Project design](design.md): responsibilities of the REPL, agent and launcher, and how they connect.
- [REPL](repl.md): persistent and nested execution.
- [Agent design](agent/README.md): state, workflow and self-modification. Component details:
  - [Recovery mode](agent/recovery.md)
  - [Model requests and code execution](agent/execution.md)
  - [Session](agent/session.md)
  - [Context](agent/context.md)
  - [System prompt](agent/system-prompt.md)
- [Acceptance scenarios](validation.md): scenarios for checking an implementation against the design.

File layout, interfaces, storage format and platform limits are documented by each implementation; see [Python](../python/README.md) and [Node.js](../node/README.md). The agent has all the permissions and limits of its host process. It is not a sandbox and cannot guarantee recovery from arbitrary damage.
