# Recovery mode

Part of the [agent design](README.md). Recovery mode has one purpose: to let normal work continue. When normal work fails, the agent pauses the task, enters recovery mode, finds and fixes the problem in the same REPL, and then returns to the original task.

For example, the agent modifies the Context code and introduces a bug, so model input can no longer be built, and retrying normal work hits the same error. Recovery mode requests the model without Context, so the model can inspect the modified code and restore a working version.

## Entry

Ordinary errors raised in the work loop enter recovery mode: failing to build model input, exceeding the token budget, a model request still failing after retries, a model refusal, or a permanent request rejection. Unrecoverable request rejections (authentication, permission, unknown model) stop the turn directly; see [error handling](execution.md#error-handling). Code errors in a cell are execution results and do not enter recovery mode; neither does user cancellation.

## How it works

To let normal work continue, the model needs to know what normal work was doing and why it failed. The initial recovery input states exactly that: the task and progress of normal work, the error it hit, and the goal of fixing the problem and returning to the task.

The model looks up everything else itself. Recovery shares the REPL, Session, system prompt and code execution with normal work, so the model can inspect history, Context and the current code as needed, find the cause, and change code or state. Recovery does not use Context to build its input, so it can repair Context itself. The recovery conversation is kept separate and does not enter normal-work model input.

## Exit and fallback

When the model considers the problem fixed, it returns a reply without tool calls; recovery ends and the agent runs the same turn again. If the problem is not fixed, the next error enters recovery mode again.

If recovery itself fails, the agent creates a new Context and resets it with a handoff pointing to the original task and the failure, then continues normal work. If another error follows two consecutive fallbacks, the turn stops. User cancellation and stopped turns skip fallback.

Recovery mode cannot undo effects, revive a process that has exited, or guarantee to fix every problem. When modifying code, it follows the [self-modification](README.md#self-modification) steps.
