# Project design: REPL and agent

The project consists of a REPL and an agent. The REPL is a persistent language runtime: variables and functions are kept between executions. The agent's code runs in this REPL, and the code the model wants to execute also runs in this REPL. Both can access the same variables and functions, so the code the model executes can do the task and can also read and change the agent's own code.

## Components

| Part | Responsibility |
| --- | --- |
| REPL | A persistent language runtime. It executes a piece of code (a cell), keeps the variables and functions defined in it, records the source it has executed, and lets a cell execute another cell while it is running |
| Agent | Code running in the REPL. It requests the model, executes the code the model returns, records history, manages context and handles errors |
| Launcher | The program entry point. It creates the REPL, executes the agent code, and closes the REPL afterwards |

The REPL only executes code and knows nothing about models, history or recovery mode. The launcher only starts and closes, and knows nothing about what the agent contains. All of the agent's behavior is written in agent code, so changing the agent never requires changing the REPL or the launcher. Each language implementation provides these three parts in its own directory.

## How it runs

After creating the REPL, the launcher executes the agent's complete code as the first cell. The agent first defines its functions and variables, then starts working: reading user input, requesting the model and executing the code the model returns. This cell keeps executing until the task ends.

When the model asks to execute code, the agent has the REPL execute that code as a new cell. The new cell runs while the first cell is still executing. When it finishes, the agent takes its output, gives it to the model as the tool result, and continues with the next round.

The code the model executes can access every variable and function in the REPL, including the agent's: the system prompt, the history, how the context is built, and the work loop.

## Changing the agent

After the model redefines one of the agent's functions in a cell, the agent uses the new version the next time it calls that function, with no restart.

The other side is that if the new version has a bug, the agent itself fails too. Changes therefore follow the steps in [self-modification](agent/README.md#self-modification); if a change stops the agent from working normally, [recovery mode](agent/recovery.md) lets work continue.

Also:

- The REPL records the source as it was executed. Once a function has been redefined, the recorded agent source is no longer the version actually in use.
- If the code the model executes hangs or makes the process exit, the agent stops too.
- Changing code does not undo external effects already produced, such as files already written.

See [REPL](repl.md) for REPL details and [Agent design](agent/README.md) for agent details.
