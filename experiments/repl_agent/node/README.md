# Node.js implementation

These notes describe this implementation’s mechanisms, limits and verification focus. They are not requirements for other languages. See the [shared design](../docs/README.md) and [project README](../README.md) for setup.

## Cooperative cancellation

The Node implementation uses cooperative `AbortSignal` cancellation. Model requests and agent retry delays observe the active signal (`active_cell.getStore()?.signal`); other abortable I/O can read and pass that signal explicitly. An external caller can supply a signal to `run_cell`. Child calls inherit the enclosing signal, so a parent expiry reaches the parent boundary. Only an aborted cell signal marks interruption; an `AbortError` raised by task-local controllers is an ordinary cell error. Expiry becomes a cell result only after evaluation unwinds. A timer cannot run while the event loop is blocked, so blocking JavaScript or a promise that ignores the signal can delay that boundary indefinitely; the executor keeps ownership and capture instead of claiming completion while code continues in the background.

Exercise deadlines and external cancellation with signal-aware waits. A competing sibling must be rejected before it changes capture; verify that the parent can still print after the rejection. An uncooperative operation must not be reported complete before it really exits.

## Execution and bindings

Asynchronous context can also reach separately started siblings, so sharing it alone does not establish membership in the active nested chain. The agent wraps the source-only raw executor with its own sequential guard, recording, output capture and deadlines, rejecting competing agent calls before touching records or shared streams.

Lexical declarations, reassignable variables and module exports behave differently when rebound, and callers retaining an old function reference keep using it; check replacements, such as the function that builds model input, through the actual calling path. Dependencies retained in local scopes reduce the effect of incidental name reuse on recording, error reporting and transport. Policy bindings such as prompt, context, tools and loops remain deliberately editable.

The REPL isolates its own package directory at `FIBONA_REPL_ENV` (defaulting to an isolated temporary directory initialized with `{"private":true}`): bare specifiers in both CommonJS `require` and dynamic ESM `import` resolve from `FIBONA_REPL_ENV/node_modules` before falling back to the working directory, while relative/absolute imports stay relative to the working directory and the agent's own runtime dependencies (`openai`) resolve from `node/node_modules`.

## Tools and storage

Only `run_cell` is exposed to the model API, and no built-in local tool catalog or task-state registry is pre-populated; task code can use Node built-ins and define reusable helpers directly in the REPL. `run_cell`'s recorded result automatically supplies output, error, status, elapsed seconds and declared timeout to the model; values from ordinary callables require explicit `console.log(...)` to enter model observations. See [cell execution timing](../docs/agent/execution.md#cell-deadlines) for measurement boundaries and unknown historical durations. A readable copy of the prompt is [prompt.md](prompt.md); requests use the live `instructions` in `agent.js`.

Before measured usage is available, `estimate_tokens` uses a character heuristic (`Math.ceil(chars / 4)`) plus a fixed 1,200-token reserve per `input_image` item, excluding `image_url` payloads and encrypted reasoning. Later estimates use measured input/output usage plus new observations and prompt/tool growth. Adjust this policy when changing models.

Sessions use single-writer versioned JSONL. The loader validates the header, sequential record identities and complete records, and rejects incompatible formats and interior corruption without overwriting them. Only an unparsable unfinished final fragment after a valid prefix is discarded; a valid final record lacking a newline is preserved. `session.records` holds the stored facts themselves, so treat it as read-only; projected model input is a separate copy.
