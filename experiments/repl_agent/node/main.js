/** Run the agent in its persistent execution environment. */
import { readFile } from "node:fs/promises";
import { REPL } from "./repl.js";

const code = await readFile(new URL("./agent.js", import.meta.url), "utf8");
const repl = new REPL();
if (!process.env.FIBONA_REPL_ENV) process.env.FIBONA_REPL_ENV = repl.envDir;
try {
  await repl.execute(code);
} finally {
  repl.close();
}
// Flush stdout and exit explicitly so lingering task handles cannot stall shutdown.
await new Promise(resolve => {
  const timer = setTimeout(resolve, 250);
  timer.unref();
  process.stdout.write("", () => {
    clearTimeout(timer);
    resolve();
  });
});
process.exit(0);
