# Context

Part of the [agent design](README.md).

The model's context window is limited, while Session keeps the full history. Context selects the model input for each request from Session and manages the context window budget.

## Input

The model input consists of the history since the last reset: user messages, model output (including tool calls) and tool results. Earlier history remains in Session, where the agent can query it when needed. History from recovery mode is not included in normal-work input.

Variables in the REPL do not enter the model input automatically; the agent prints them in a cell when needed.

When a single tool result is too long, the input keeps only its beginning and end and points to the history record holding the full content. Session always keeps the full output.

After a reset, the input starts with the handoff written by the agent. After a process restart, the input starts with a note that earlier REPL variables are lost and only the history was restored.

## Reset

When the context grows too long, the agent decides when to reset. It writes a handoff stating the task goal, current progress and where key information is. A reset only changes later model input: it does not delete history, clear REPL variables or generate a summary automatically.

A reset never separates tool calls from their results. If it happens in the middle of a batch of tool calls from one response, the whole batch and its results are kept, so every tool result sent to the model has its matching call.

## Budget

Before each request, the agent estimates the context size from the token usage the provider reported for the previous request, plus the content added since then, mostly tool results; before any usage is reported, it estimates from text length. Near the window limit, it prompts the agent to write a handoff and reset. Over the limit, it does not send the request and enters recovery mode.

Recovery mode does not use Context, so if Context is broken, recovery can still repair it.
