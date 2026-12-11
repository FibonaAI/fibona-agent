# Model requests and code execution

Part of the [agent design](README.md).

## Model requests

Before each model request, the request and the model configuration in effect are recorded in history; after the response or error arrives, its content, token usage and error details are recorded. If the process exits before the response is recorded, the outcome of that request is unknown, and it is not resent after a restart.

The model configuration, system prompt and tool definitions can all be modified by the agent; each request uses their current values. The session identity is the default prompt cache key, so the key stays the same across context resets, retries, recovery and restarts.

## Model output

The model's only tool executes code in the REPL; its arguments are the code and an optional timeout. Only complete responses execute tool calls. Model output is saved in full, including content that later requests must send back unchanged. A call to an unknown tool or with invalid arguments returns an error result without executing code.

A complete reply without tool calls ends the turn. A response with tool calls does not end it, even if it also contains reply text: the whole batch is executed, then the model is requested again. Text printed in a cell does not end the turn either. In recovery mode, a reply without tool calls ends the repair, and normal work resumes the same turn.

## Cell execution

Cells started by the model and cells nested in code go through the same execution logic in the agent: before execution, record the code, parent cell, related tool call and timeout; during execution, capture output; after execution, record the output, error, status and duration.

When code fails, the output and error are returned to the model as the execution result. When execution is cancelled, the interruption is recorded and the cancellation continues upward. Only cells started by the model produce tool results; the model sees a nested cell's output only if the parent cell prints it. Effects already produced remain after errors, timeouts or rollback.

## Cell timeouts

Each cell has a default timeout that the agent can change; the model can also set one per call. On timeout, the cell stops and returns a timeout error with the output so far, without affecting later cells. Each implementation states which code it can interrupt. A timeout does not terminate subprocesses or roll back effects.

Execution duration is returned to the model together with the timeout, so the model sees the actual cost. A parent cell's duration includes its children. Old records and cells marked as interrupted at restart have no duration.

## Error handling

| Situation | Handling |
| --- | --- |
| Invalid tool call | Return an error result; no code runs |
| Code error or timeout in a cell | Return an error result; no retry |
| Model refusal, model request still failing after retries, other permanent request rejection, or an error while building context or in the work loop | Enter recovery mode |
| Unrecoverable request rejection (authentication, permission, unknown model) | Stop the turn without recovery |
| User cancellation | Raise directly; no recovery |

When a turn stops, interactive mode reports the reason and waits for new input; single-task mode raises the error.

## Output audiences

Cell output and errors are for the model. History keeps the full content; overly long parts are truncated when sent to the model. The model's reply text, including refusals, is for the user and is shown once before tools execute. Reasoning and failed or retried responses stay in history and are not shown to the user.
