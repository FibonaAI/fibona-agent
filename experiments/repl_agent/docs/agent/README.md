# Agent design

The agent is code in the REPL's first cell and can be modified. Its relationship with the REPL is described in the [project design](../design.md).

## State

| State | Contents | Lifetime |
| --- | --- | --- |
| Runtime | Variables, functions and resources in the REPL | Lives with the process; enters model input only when printed |
| Session | Complete append-only history of user input, model output, executed code and results | Kept in full after a context reset; can be persisted across process restarts |
| Context | The part of history sent to the model in each request | Rebuilt for every request; can be reset |

Resetting the context affects only model input, not history or variables. After a process restart, persisted history can be restored, but variables cannot. The agent has no built-in task state or local tools; it defines them in the REPL when needed.

## Startup

At startup the agent creates the prompt, model configuration, Session and Context, and checks the configuration. Cells or tool calls left unfinished by a previous process are marked as interrupted and not re-executed. It then records the agent source for this startup and starts reading user input. Errors during startup are raised directly, because no workflow exists yet that could fix them.

## Workflow

Each user input is recorded once, then the work loop runs: build the model input and check the token budget, request the model, execute the returned tool calls, and repeat. The turn ends when the model returns a complete reply without tool calls.

An ordinary error in the work loop enters recovery mode; after the fix, the same turn runs again. If another error follows two consecutive failed recoveries, the turn stops. A model refusal is an error too and enters recovery mode. An unrecoverable request rejection (authentication, permission, unknown model) stops the turn directly. User cancellation is raised directly.

The model's reply text is shown to the user; cell output goes only to the model. A model reply ends the turn but does not mean the task is necessarily done. An error in cell code is returned to the model as an execution result and does not trigger recovery.

## One model step

Normal work and recovery mode use the same steps:

1. Request the model and record the request and response.
2. Execute only complete responses. Incomplete or failed responses are kept as records, and their tool calls are not executed.
3. Execute tool calls in order. A call with invalid arguments returns an error result without executing code.
4. If execution stops partway, add error results for the remaining calls in the batch.

When the model returns neither tool calls nor reply text, it is reminded to continue. Incomplete, failed and empty responses share a limited number of retries; when they run out, the failure is handled as an ordinary error. Network-level retries are handled by the model client.

## Recovery mode

After an error in the work loop, the task pauses and enters [recovery mode](recovery.md). Recovery builds its input without Context, fixes the problem in the same REPL, and then continues the same turn.

## Self-modification

The agent can redefine any of its own code. Later calls use the new definition; calls already running and previously saved references keep the old one. Before changing something, check its actual behavior, then:

1. Keep the current working definition and any needed state.
2. Replace it with the new definition.
3. Verify through the actual call path.
4. If verification fails, restore the original definition in the same cell.

Rollback must not depend on another model request or on the feature that was broken, and it does not undo external effects. New definitions survive context resets and recovery mode but are lost on process restart; code in the history is never re-executed automatically.

Component details: [recovery mode](recovery.md), [model requests and code execution](execution.md), [Session](session.md), [Context](context.md), [system prompt](system-prompt.md). Acceptance scenarios: [validation](../validation.md).
