# Python implementation

These notes describe this implementation’s mechanisms, limits and verification focus. They are not requirements for other languages. See the [shared design](../docs/README.md) and [project README](../README.md) for setup.

## Execution and bindings

Python asynchronous cancellation is delivered at supported waiting points; some synchronous work requires additional platform facilities. The executor associates ownership with the current asynchronous task and rejects competing tasks. The agent wraps the source-only raw executor with its own sequential guard, recording, output capture and deadlines, rejecting competing agent calls before touching records or shared streams.

Python functions resolve global names in their defining namespace when called, so rebinding a helper, such as the function that builds model input, affects later calls; callers retaining the old reference keep using it. Function-local imports reduce the effect of incidental name reuse on recording, error reporting and transport. Policy bindings such as prompt, context, tools and loops remain deliberately editable. Task-code `SystemExit` is captured as an ordinary cell error rather than terminating the agent; external cancellation retains its control meaning.

Before running the agent cell, `main.py` replaces its own script directory in `sys.path` with `""` (the current working directory) so task imports do not collide with the launcher or agent source files.

## Tools and storage

Only `run_cell` is exposed to the model API, and no built-in local tool catalog or task-state registry is pre-populated; task code can use standard Python libraries and define reusable helpers directly in the REPL. `run_cell`'s recorded result automatically supplies output, error, status, elapsed seconds and declared timeout to the model; values from ordinary callables require explicit `print(...)` to enter model observations. See [cell execution timing](../docs/agent/execution.md#cell-deadlines) for measurement boundaries and unknown historical durations. A readable copy of the prompt is [prompt.md](prompt.md); requests use the live `instructions` in `agent.py`.

Before measured usage is available, `estimate_tokens` uses a character heuristic (`ceil(chars / 4)`) plus a fixed 1,200-token reserve per `input_image` item, excluding `image_url` payloads and encrypted reasoning. Later estimates use measured input/output usage plus new observations and prompt/tool growth. Adjust this policy when changing models.

Sessions use single-writer versioned JSONL. The loader validates the header, sequential record identities and complete records, and rejects incompatible formats and interior corruption without overwriting them. Lone surrogates in text, such as undecodable file names, are stored as JSON escapes and load back unchanged. Only an unparsable unfinished final fragment after a valid prefix is discarded; a valid final record lacking a newline is preserved. `session.records` holds the stored facts themselves, so treat it as read-only; projected model input is a separate copy.
