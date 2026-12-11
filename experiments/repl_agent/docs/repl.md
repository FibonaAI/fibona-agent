# REPL

Part of the [project design](design.md). The REPL executes code persistently; model requests, history, context and recovery are implemented by the [agent](agent/README.md).

## Interface

The REPL can create a runtime, bind names in its namespace, execute source and wait for the result, read the source history, and close the runtime.

The execution interface and source history are available before the first cell runs. Source history includes the cell currently running and cells that failed. Each REPL has its own namespace. If every cell ran in a new process, objects and the running agent could not be kept, so the REPL must be persistent.

## Nested execution

A running cell can execute and await a child cell; the parent continues after the child finishes. While a cell is running, a cell started from anywhere other than inside it is rejected before it runs instead of being queued. The REPL does not schedule cells in the background; an asynchronous task started in a cell but not awaited is outside that cell's output capture and cleanup.

The first cell is the agent itself, not a model tool call, so the first cell started by the model may have no parent in the history even though it runs nested.

## Errors

When execution fails, the error is raised to the caller and changes already made remain. The REPL does not record history or turn errors into tool results. After an error or cancellation, the runtime stays usable. When the first cell finishes, including by exception, the launcher closes the REPL's resources. [Cell timeouts](agent/execution.md#cell-timeouts) are handled by the agent.
