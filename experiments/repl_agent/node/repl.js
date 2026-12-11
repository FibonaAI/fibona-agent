/** Persistent native Node REPL; no model, session, capture or interaction policy. */
import { AsyncLocalStorage } from "node:async_hooks";
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { Recoverable, start } from "node:repl";
import { PassThrough } from "node:stream";
import { fileURLToPath, pathToFileURL } from "node:url";
import { Script } from "node:vm";

const PACKAGE_NODE_MODULES = fileURLToPath(new URL("./node_modules", import.meta.url));
/** Unwrap REPL syntax errors and recompile them: node:repl's top-level-await rewrite can empty or garble V8's message. */
const replError = (error, code, filename) => {
  const actual = error instanceof Recoverable && error.err ? error.err : error;
  // Keep informative REPL messages (e.g. its static-import hint); recompile only empty or wrapper-garbled ones.
  if (actual?.name !== "SyntaxError" || (actual.message?.trim() && !/Unexpected token '\n'\s*$/.test(actual.message))) return actual;
  for (const source of [code, `(async () => {${code}\n})`]) {
    try {
      new Script(source, { filename });
    } catch (diagnosed) {
      if (diagnosed?.name === "SyntaxError" && !/await is only valid/.test(diagnosed.message)) return diagnosed;
    }
  }
  return actual;
};

const isBareSpecifier = s => Boolean(s) && !s.startsWith(".") && !s.startsWith("/") && !s.startsWith("#") && !/^[a-zA-Z][a-zA-Z\d+.-]*:/.test(s);

export class REPL {
  scope = new AsyncLocalStorage();
  active = undefined;

  constructor({ envDir } = {}) {
    const configured = envDir ?? (process.env.FIBONA_REPL_ENV || undefined);
    this._ownsEnvDir = !configured;
    this.envDir = configured ? resolve(configured) : mkdtempSync(join(tmpdir(), "fibona-repl-env-"));
    mkdirSync(this.envDir, { recursive: true });
    const envPkg = join(this.envDir, "package.json");
    if (!existsSync(envPkg)) writeFileSync(envPkg, '{"private":true}\n');

    this.input = new PassThrough();
    this.output = new PassThrough();
    this.output.resume();
    this.server = start({ input: this.input, output: this.output, terminal: false, prompt: "", useGlobal: false });
    // The native REPL exposes WebCrypto through an accessor that rejects `var crypto = require("node:crypto")`;
    // a plain data property behaves like the global in an ordinary Node script.
    Object.defineProperty(this.server.context, "crypto", { value: globalThis.crypto, writable: true, configurable: true });
    const envNodeModules = join(this.envDir, "node_modules");
    if (Array.isArray(this.server.context.module?.paths)) {
      for (const dir of [PACKAGE_NODE_MODULES, envNodeModules]) {
        if (!this.server.context.module.paths.includes(dir)) this.server.context.module.paths.unshift(dir);
      }
    }
    const replParent = pathToFileURL(join(process.cwd(), "repl")).href;
    const envParent = pathToFileURL(envPkg).href;
    this.hooks = registerHooks({
      resolve(specifier, context, nextResolve) {
        if (context.parentURL === replParent && isBareSpecifier(specifier)) {
          const origParent = context.parentURL;
          try {
            return nextResolve(specifier, { ...context, parentURL: envParent });
          } catch (error) {
            if (error?.code !== "ERR_MODULE_NOT_FOUND") throw error;
            return nextResolve(specifier, { ...context, parentURL: origParent });
          }
        }
        return nextResolve(specifier, context);
      },
    });
    // The native evaluator routes runtime exceptions through its domain, not eval's callback.
    this.server._domain.on("error", error => this.active?.reject(error));
    this.history = [""];
    this.bind({ run_cell: code => this.execute(code), In: this.history, console });
  }

  bind(names) {
    // Shadow native accessors locally rather than invoking setters on host globals.
    for (const [name, value] of Object.entries(names)) {
      Object.defineProperty(this.server.context, name, { value, writable: true, configurable: true, enumerable: true });
    }
  }

  async execute(code) {
    if (this.active !== this.scope.getStore()) {
      throw new Error("Concurrent cells are not supported; await run_cell directly");
    }
    const parent = this.active;
    const frame = {};
    this.active = frame;
    this.history.push(code);
    try {
      return await this.scope.run(frame, () => new Promise((resolve, reject) => {
        frame.reject = reject;
        const filename = `cell-${this.history.length - 1}.js`;
        this.server.eval(code + "\n", this.server.context, filename, (error, value) => {
          if (error) reject(replError(error, code, filename));
          else resolve(value);
        });
      }));
    } finally {
      this.active = parent;
    }
  }

  close() {
    this.hooks?.deregister();
    this.server.close();
    this.input.destroy();
    this.output.destroy();
    this.scope.disable();
    if (this._ownsEnvDir) rmSync(this.envDir, { recursive: true, force: true });
  }
}
