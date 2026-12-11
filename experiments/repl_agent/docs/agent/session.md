# Session

Part of the [agent design](README.md). Session is the complete, append-only history of the agent's run. It does not store REPL variables and does not decide the model input; [Context](context.md) does.

## History records

Each record has a number, a type and a time. Record types: session identity, agent source, user message, model request, model response or request error, retry, cell start and end, tool call error, entering recovery mode, context reset, recovery failure, and turn stop.

Records relate in fixed ways: a response answers a request, a cell end answers a cell start, and a cell result or tool call error answers a model tool call. Each operation has exactly one result, and no result is attached to the wrong call. A missing result only means no result was recorded; the operation may have partly or fully run, and it is never re-executed. Records produced in recovery mode are marked, and normal-work model input excludes them.

## Persistence

Session can stay in memory or be written to a file. When written to a file, a record is added to memory only after it is written successfully; a failed write raises an error. When a file is loaded, only an incomplete last record is repaired; any other damage is reported as an error and the file is left unchanged.

## Conversion to model input

User messages and model output become model input directly. Cells started by the model and tool call errors become tool results, including duration and timeout. Other records stay only in history. Every tool call sent to the model must have its matching result.

## Process restart

A restart restores only the history, not variables or external state. Cells that did not finish last time are marked as interrupted, and tool calls that never started get error results stating that their effects are unknown. A restart does not resend requests or re-execute code, and repeated restarts do not add duplicate records.

For example, if the process exits while a cell is writing a report, the report may be complete, incomplete or missing. Before continuing, the agent should check the report's actual state.
