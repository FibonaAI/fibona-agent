# Agent design

The agent is ordinary editable code in the REPL's first cell. It owns what the model sees, how accepted calls execute, how evidence is retained and how work resumes after failure. The [project design](../design.md) explains its relationship with the REPL. This page describes the agent’s internal state and how its components work together.

## Core decisions

Normal work selects input through Context. Recovery builds independent input from the same Session. Both use the same model access, response handling and recorded executor. Recovery is a mode of this agent, not another process or a second agent implementation.

Keep three roles distinct:

| State | Purpose | Lifetime and visibility |
| --- | --- | --- |
| Execution environment | Variables, functions, working notes, clients and other resources retained in the REPL | Current process; inspectable from cells, not automatically sent to the model or restored on restart |
| Session | Append-only evidence of what was submitted, observed and executed | In memory or persistent storage; complete even after context reset |
| Context | Selection and presentation of evidence for the next request | Rebuildable view; does not own history or live objects |

No built-in task-state container or local tool registry is pre-populated. The agent can create ordinary variables, notes and helpers in the REPL as needed, update them deliberately and emit relevant selections through cell output. Context reset and recovery preserve live REPL state; a new process starts fresh unless the agent deliberately persists and restores selected information.

## Startup and interaction

1. Define the complete agent in the persistent namespace; retain raw execution and access to its source.
2. Establish editable prompt/settings, session, context and user-facing reply output. Validate required configuration and acquire resources as needed.
3. Repair unfinished historical executions without replaying them, then record this startup's complete agent source.
4. Read a non-empty user input, record it once and start normal work. Blank input is ignored; later turns share the live environment.
5. On EOF or an unhandled exit, release agent-owned resources. The launcher closes the REPL after the first cell returns.

A single-task entry may run one input and return. Loading history does not automatically restart the old task; explicit input starts work. Initialization errors propagate with cleanup because there is no valid work loop to repair yet.

## Normal work

```text
record the user input once
repeat:
    try:
        run the current work loop
        finish this turn
    on an ordinary loop failure:
        await the current recovery flow
        # Retry this same turn after it returns; after two consecutive
        # fallbacks, a further failure stops the turn.
    on an explicit model stop:
        leave the turn; an interactive session reports it and reads new input
    on cancellation or unusable recording infrastructure:
        propagate and clean up

work loop:
    build input with the current Context
    check the request budget
    run a shared model step
    if a complete reply has nonblank text and no calls: finish the turn
    if it handled tools: repeat with updated evidence
    otherwise: continue or propagate an explicit stop
```

Resolve replaceable policies through current live bindings on subsequent invocations. Active calls are not rewritten by rebinding a name. A normal iteration uses a matching session and Context; do not send one log's projected calls while recording results in another.

Accepted model reply text stays in history and is shown to the user once before executing tools. Cell output (`print` / `console.log`) is captured as model observations rather than user-facing prose. Normal completion requires a complete accepted response with nonblank ordinary reply text and no tool calls. The response is recorded and displayed; the REPL remains alive. This ends the current invocation, not a proof that the task is correct. Empty and reasoning-only output do not finish the turn. An ordinary cell error, including task code `SystemExit` in Python, is an observation for the next model step, not itself a reason to enter recovery.

## Shared model step

Normal work and recovery use the same sequence:

1. Make a recorded request with explicit input.
2. Accept only a complete response for execution. Preserve incomplete output as evidence, without executing it or replaying it as accepted calls.
3. Process tool calls sequentially. Invalid arguments produce a result explaining the dispatch error; valid calls use recorded execution. Ordinary execution errors remain results.
4. Continue after tools. A response with tools executes its complete batch even when it also contains reply text; cell output cannot end the invocation.
5. If dispatch stops early, resolve unanswered calls in this step's batch without executing them. Do not close active enclosing cells or another step's pending siblings.

Requests driving this step allow the model to choose code execution or an ordinary final reply. A completed response with neither calls nor nonblank reply text retains valid provider output and receives a continuation reminder within the same bounded attempt budget. Exhaustion follows the same failure path as other exhausted response retries: normal work enters recovery; failure during recovery uses its existing fallback. Refusal and rejections the model cannot repair stop explicitly; see [failure boundaries](execution.md#failure-boundaries).

Use a bounded response retry policy for incomplete output and transient provider failures. Attempts concern the same selected input, and retries must never repeat already executed effects. Record retry decisions. Transport retries belong to the provider client and must be considered separately so total retry behavior is understandable. Permanent failures and exhausted attempts leave the step.

Retry policy balances a chance to recover from transient failure against the cost of delaying work. Waiting between failed attempts can avoid repeatedly hitting an overloaded service. Cancellation and unusable storage are never retryable model failures.

## Recovery mode

An ordinary failure escaping the normal work loop pauses the task and starts recovery. Recovery uses fresh input built independently of normal Context, while sharing the same REPL, live state, history, prompt and execution capabilities.

Repair aims to make normal work usable again. When it returns, the agent resumes the same user turn. If repair fails ordinarily, it creates a fresh Context with a diagnostic handoff; cancellation and failed fallback propagate.

[Recovery mode](recovery.md) explains entry conditions, independent input, repair, fallback and return to the task.

## Self-modification and dependency stability

Source history, recorded facts and live bindings may disagree. Inspect them together with actual behavior before changing a capability.

Verify a replacement through the actual calling path: callers retaining an old reference may continue to use the old definition.

```text
identify the intended change and affected callers/dependencies
→ preserve working definitions and necessary state
→ install the candidate
→ check through its actual usage path
→ restore within the same cell if the check fails
```

Rollback must not require another model request or the broken capability. Saved references are not snapshots of mutable dependencies. Code rollback does not undo external effects. For behavior that can only be evaluated later, retain an independent rollback path and state what remains unverified.

Changes to shared bindings can affect dependencies of foundational capabilities. Implementations should limit damage from incidental name reuse while keeping policy editable; retained references do not freeze mutable state.

The prompt should encourage bounded investigations that resolve a specific unknown, checks against the actual deliverable and constraints, preservation of useful progress and explicit uncertainty. Mechanisms belong in code; durable guidance belongs in prompt sections; changing task progress belongs in REPL state and evidence.

## Local helpers

Only code execution (`run_cell`) is exposed as a model tool. The agent starts without a pre-populated local tool catalog or built-in task helpers; cell code can use standard language libraries directly and define reusable helpers in the REPL as needed.

Reusable functions defined in cells or loaded from files follow the same self-modification discipline as agent code: test before relying on them, preserve working definitions before replacement, check real callers and roll back within the same cell if verification fails. Return values enter model context only when explicitly printed/logged.

Live definitions survive context reset and recovery in the current process. Restart restores evidence, not in-memory definitions. Reuse across processes requires explicit source saving and loading; session history is never automatically replayed as installation.

## Components

| Component | Responsibility | Detail |
| --- | --- | --- |
| Recovery | Independent repair input, fallback and continuation of the current task | [Recovery mode](recovery.md) |
| Prompt | Editable identity, working strategy, environment overview, component guidance and reflection | [System prompt](system-prompt.md) |
| Model access | Explicit input and current request settings; recording separate from raw access | [Execution](execution.md) |
| Recorded execution | Shared REPL execution, deadlines, evidence and separate output audiences | [Execution](execution.md) |
| Session | Append-only facts, projection and restart repair | [Session](session.md) |
| Context | Input selection, reset and budget management without automatic summarization | [Context](context.md) |

These components are responsibilities within the same live agent. Only cell execution is a model tool; other capabilities are available to cell code. [Behavioral properties](../validation.md) illustrate the resulting behavior.
