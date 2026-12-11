# Acceptance scenarios

Scenarios for checking whether an implementation follows the [design](README.md).

| Scenario | Expected result |
| --- | --- |
| Replace a definition in a cell | Later cells and actual callers use the new definition |
| Launch from another directory | The agent source runs once; the REPL is closed however the run ends |
| Run a nested cell; start another cell at the same time | Nesting works; the other cell is rejected before it runs |
| Code in a cell raises | An error result is returned; changes already made remain; the agent keeps running |
| A cell prints; the model replies | Printed output goes only to the model; the reply is shown to the user once |
| A cell times out | It stops and returns an error with the output so far; later cells are unaffected; duration and timeout are returned |
| Cancel a cell, model request or recovery | Cancellation is raised; recovery is not entered |
| An incomplete response contains tool calls; a tool call is invalid | No code runs; retry or return an error result |
| The model returns an empty response | Remind and retry; enter recovery when retries run out |
| Unrecoverable request rejection | The turn stops; interactive mode waits for new input |
| Model refusal, or other permanent request rejection | Enter recovery mode |
| Repeated errors | After two consecutive fallbacks, the next error stops the turn |
| A reply also contains tool calls; a cell prints a final-looking result | Tool calls run and work continues; printed output does not end the turn |
| Reset the context in the middle of a tool call batch; the reset record fails to write | The batch and its results are kept whole; a failed reset leaves the context unchanged |
| Approach or exceed the token budget | Near the limit, remind to reset; over it, enter recovery before sending |
| The process exits mid-execution and is restarted twice | Nothing is re-executed; records are not duplicated; unknown effects are stated |
| Load a damaged history file | Only an incomplete last record is repaired; other damage is reported |
| Break Context or the work loop | Recovery fixes it and the turn continues |
| Replace a helper, then reset the context or restart | Kept after reset and recovery; not restored after restart |
| Several inputs, then end of input | Each input is recorded once; resources are closed |

Native code and subprocesses may keep running after a timeout.
