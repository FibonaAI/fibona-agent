/** Cell 0: the complete editable Node agent; evaluated as source, not imported by the host. */
// var keeps agent bindings replaceable in the native REPL; load Node built-ins on demand so task cells can declare fs/path/os with const.

var is_nonneg_number = value => typeof value === "number" && Number.isFinite(value) && value >= 0;

// Defaults match GPT-6 Astra; requests read these live, explicit options override them.
var model_options = {
  model: process.env.FIBONA_MODEL ?? "gpt-6-astra",
  max_output_tokens: Number(process.env.FIBONA_MAX_OUTPUT_TOKENS ?? 128000),
  reasoning: { effort: process.env.FIBONA_REASONING_EFFORT ?? "medium" },
  include: ["reasoning.encrypted_content"],
};
var context_window = Number(process.env.FIBONA_CONTEXT_TOKENS ?? 1050000);
var context_reserve_tokens = Number(process.env.FIBONA_CONTEXT_RESERVE_TOKENS ?? 16384);

if (process.env.FIBONA_EXTRA_BODY) {
  const extra_body = JSON.parse(process.env.FIBONA_EXTRA_BODY);
  if (!extra_body || typeof extra_body !== "object" || Array.isArray(extra_body)) {
    throw new Error("FIBONA_EXTRA_BODY must be a JSON object");
  }
  Object.assign(model_options, extra_body);
}

if (
  !Number.isFinite(context_window)
  || !Number.isFinite(model_options.max_output_tokens)
  || !Number.isFinite(context_reserve_tokens)
  || !(
    context_window > 0
    && model_options.max_output_tokens > 0
    && context_reserve_tokens > 0
    && context_reserve_tokens < context_window
  )
) {
  throw new Error("Require positive output/reserve limits with reserve smaller than context window");
}
if (!process.env.OPENAI_API_KEY) {
  throw new Error("OPENAI_API_KEY is required; set it in .env or the environment");
}

var api_retries = Number(process.env.FIBONA_API_RETRIES ?? 2);
if (!Number.isInteger(api_retries) || api_retries < 0) {
  throw new Error("FIBONA_API_RETRIES must be a non-negative integer");
}

var request_timeout = 600; // Seconds per model HTTP request.
var cell_timeout = 300; // Default seconds per recorded cell.


// Named sections composed for every request; edits affect future requests.
var instructions = {
  Identity: "You are fibona agent, an agent that can understand and modify itself in real time to achieve self-evolution.",
  Work: "Understand the user's task and goals, and do your utmost to complete them autonomously.",
  Environment: `Your code runs in a persistent Node.js REPL. run_cell is your only tool, used to execute code in this REPL.

You and run_cell share the same REPL environment. You can inspect the code in the REPL to understand yourself, and redefine or replace your own code to iterate on yourself. Be careful, because changes can break your code and prevent you from continuing.

The REPL runs in an isolated Node.js (\`process.execPath\`) that includes the agent's own dependencies. This environment is used only by the REPL and is fully isolated from the task environment; you can install packages into it for use inside the REPL with the \`npm\` next to \`process.execPath\` and \`--prefix "$FIBONA_REPL_ENV"\`.

Subprocesses use the task environment by default; its setup and dependencies depend on the specific task. Subprocesses have no deadline of their own; pass a \`timeout\` option when starting one.

The following key components are all defined in the REPL.

## instructions

The instructions passed to the model, which are also this text. They are organized into structured sections for easier modification and iteration.

## session

Append-only, persisted historical facts, including all historical messages, executed code, and related output and errors. You can use them to understand the past across contexts.

## context

Organizes and manages the context sent to the model. You can inspect context-window usage and actively invoke handoff compaction. A compaction reminder appears near the window limit.

Context compaction only changes the context sent to the model; it does not modify the REPL environment.

## run_cell

run_cell is your only tool, used to execute code in this REPL. It adds recording and timeout handling.

Because cell code executes directly in the REPL, manage variables carefully to prevent unbounded memory growth in the current REPL.

Make good use of code execution and the persistent REPL: you can do multiple things within a single cell and share data across cells to work more efficiently.

Cell output (console.log) automatically enters the context instead of being shown to the user.`,
  "Self-iteration": `Compare your expectations with actual outcomes, identify differences, reflect proactively, collect and analyze historical behavior, expand your capabilities and tools, and modify and iterate on yourself.

Redefinitions in the REPL take effect immediately: dynamic lookups use the new definitions, while active calls and saved old references remain unchanged. Preserve working definitions and necessary state before making changes. After replacement, verify through actual callers; if verification fails, restore them within the same cell rather than relying on the broken capability to roll back.`,
  "Recovery mode": `When a failure prevents normal mode from continuing, the agent enters recovery mode.

Recovery mode uses the same REPL and shares basic capabilities such as instructions, run_cell, and session, but uses an independent context. Its goal is to restore normal-mode operation.`,
};

var compose_instructions = () =>
  Object.entries(instructions)
    .filter(([, text]) => text)
    .map(([name, text]) => `# ${name}\n${text}`)
    .join("\n\n");


// Session: append-only JSONL history; views are derived, never persisted separately.
var in_recovery = false;

var is_accepted_response = record =>
  record.type === "model_response" && record.status === "completed" && record.accepted !== false;

/** Append-only JSONL log of session facts. */
var Session = class Session {
  constructor(file = null) {
    const fs = require("node:fs");
    const path = require("node:path");
    const os = require("node:os");
    const { randomUUID } = require("node:crypto");

    this.path = file ? path.resolve(file.replace(/^~(?=\/|$)/, os.homedir())) : null;
    this.records = [];
    this.resumed = false;

    if (this.path && fs.existsSync(this.path)) {
      const raw = fs.readFileSync(this.path);
      const decoder = new TextDecoder("utf-8", { fatal: true });
      for (let offset = 0; offset < raw.length;) {
        const nl = raw.indexOf(10, offset);
        const end = nl < 0 ? raw.length : nl + 1;
        let record;
        try {
          record = JSON.parse(decoder.decode(raw.subarray(offset, end)));
        } catch {
          if (!this.records.length || nl >= 0) {
            throw new Error("Invalid session log; expected version 4 JSONL");
          }
          fs.truncateSync(this.path, offset);
          break;
        }
        if (!record || typeof record !== "object" || Array.isArray(record) || typeof record.type !== "string") {
          throw new Error("Invalid session record; expected version 4 JSONL");
        }
        this.records.push(record);
        offset = end;
        if (nl < 0) fs.appendFileSync(this.path, "\n");
      }
      if (this.records.length && (this.records[0].type !== "session" || this.records[0].version !== 4)) {
        throw new Error("Unsupported session log; expected version 4 JSONL");
      }
      this.resumed = this.records.length > 0;
    }

    if (!this.records.length) {
      this.append("session", { version: 4, session_id: randomUUID().replaceAll("-", "") });
    }
  }

  append(type, data = {}) {
    const fs = require("node:fs");
    const path = require("node:path");

    const record = { ...data, id: this.records.length, type, time: new Date().toISOString() };
    if (in_recovery && type !== "context_reset") record.recovery = true;

    if (this.path) {
      fs.mkdirSync(path.dirname(this.path), { recursive: true });
      fs.appendFileSync(this.path, `${JSON.stringify(record)}\n`, { mode: 0o600 });
    }
    this.records.push(record);
    return record.id;
  }

  get messages() {
    const out = [];
    for (const r of this.records) {
      if (r.type === "message") out.push(r.message);
      else if (is_accepted_response(r)) out.push(...r.output);
    }
    return out;
  }

  get cells() {
    const cells = new Map();
    for (const r of this.records) {
      if (r.type === "cell_start") {
        cells.set(r.id, {
          cell_id: r.id,
          parent_cell_id: r.parent_cell_id ?? null,
          call_id: r.call_id ?? null,
          code: r.code,
          output: "",
          error: null,
          status: "running",
          timeout_seconds: r.timeout ?? null,
          elapsed_seconds: null,
        });
      } else if (r.type === "cell_end" && cells.has(r.cell_id)) {
        Object.assign(cells.get(r.cell_id), {
          output: r.output,
          error: r.error,
          status: r.status,
          elapsed_seconds: r.elapsed_seconds ?? null,
        });
      }
    }
    return [...cells.values()];
  }

  get usage() {
    return this.records
      .filter(r => r.type === "model_response" && r.usage)
      .map(r => ({ response_id: r.id, ...r.usage }));
  }
};


// History projection and interrupted-call repair.
/** Project session records from `start` into Responses API input items. */
var project_messages = (log, start = 0, { max_output_chars = null, recovery = false } = {}) => {
  const messages = [];
  const records = log.records;
  for (const record of records.slice(start)) {
    if (Boolean(record.recovery) !== recovery) continue;
    if (record.type === "message") {
      messages.push(record.message);
    } else if (is_accepted_response(record)) {
      messages.push(...record.output);
    } else if (record.type === "cell_end" || record.type === "tool_error") {
      const call_id = record.type === "cell_end" ? records[record.cell_id]?.call_id : record.call_id;
      if (call_id == null) continue;
      const result = record.type === "cell_end"
        ? {
            cell_id: record.cell_id,
            output: record.output,
            error: record.error,
            status: record.status,
            timeout_seconds: records[record.cell_id]?.timeout ?? null,
            elapsed_seconds: record.elapsed_seconds ?? null,
          }
        : { error: record.error };
      for (const key of ["output", "error"]) {
        const value = result[key];
        if (max_output_chars && typeof value === "string" && value.length > max_output_chars) {
          const half = Math.floor(max_output_chars / 2);
          result[key] = `${value.slice(0, half)}\n[Shortened; full ${key}: session.records[${record.id}].${key}]\n${value.slice(-half)}`;
        }
      }
      messages.push({ type: "function_call_output", call_id, output: JSON.stringify(result) });
    }
  }
  return messages;
};

/** Map unfinished function_call IDs to their response_id and optional cell_id. */
var pending_calls = (log, { recovery = null } = {}) => {
  const pending = new Map();
  const records = log.records;
  for (const record of records) {
    if (recovery !== null && Boolean(record.recovery) !== recovery) continue;
    if (is_accepted_response(record)) {
      for (const item of record.output) {
        if (item.type === "function_call") pending.set(item.call_id, { response_id: record.id, cell_id: null });
      }
    } else if (record.type === "cell_start" && pending.has(record.call_id)) {
      pending.get(record.call_id).cell_id = record.id;
    } else if (record.type === "cell_end") {
      pending.delete(records[record.cell_id]?.call_id);
    } else if (record.type === "tool_error") {
      pending.delete(record.call_id);
    }
  }
  return pending;
};

/** Close interrupted tool calls without replaying their side effects. */
var repair_pending = (log = null, response_id = null) => {
  log ??= session;
  const current = active_cell.getStore()?.cell_id ?? null;
  const error = "Execution interrupted; effects unknown. Inspect before retrying.";
  for (const [call_id, pending] of pending_calls(log)) {
    if (pending.cell_id !== null && pending.cell_id === current) continue;
    if (response_id !== null && pending.response_id !== response_id) continue;
    if (pending.cell_id === null) log.append("tool_error", { call_id, response_id: pending.response_id, error });
    else log.append("cell_end", { cell_id: pending.cell_id, status: "interrupted", output: "", error });
  }
};


// Cell execution: the only model-facing tool; other capabilities are ordinary JavaScript.
var cell_tool = {
  type: "function",
  name: "run_cell",
  description:
    "Execute JavaScript with top-level await in the persistent REPL. "
    + "Log observations explicitly; trailing expression values are not captured. "
    + "Await nested cells sequentially, never concurrently. "
    + "Returns captured output or an error stack.",
  strict: true,
  parameters: {
    type: "object",
    properties: {
      code: { type: "string" },
      timeout: {
        type: ["number", "null"],
        description: "Positive cell budget in seconds; null uses cell_timeout (initially 300).",
      },
    },
    required: ["code", "timeout"],
    additionalProperties: false,
  },
};

var execute = run_cell; // Retain the REPL's raw execution capability.
var cell_execution = { scope: new (require("node:async_hooks").AsyncLocalStorage)(), active: undefined };
var active_cell = new (require("node:async_hooks").AsyncLocalStorage)();

var resolve_cell_timeout = value => {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) {
    throw new TypeError("Cell timeout must be a finite positive number of seconds");
  }
  return value;
};

/** Execute and record code in the persistent REPL with output capture and timeout handling. */
var run_cell = async function run_cell(code, { call_id = null, timeout = null, signal = null } = {}) {
  if (typeof code !== "string" || !code.trim()) throw new TypeError("code must be a non-empty string");
  const seconds = resolve_cell_timeout(timeout ?? cell_timeout);
  signal?.throwIfAborted();

  const previous = cell_execution.active;
  if (previous !== cell_execution.scope.getStore()) {
    throw new Error("Concurrent cells are not supported; await run_cell directly");
  }
  const owner = {};
  cell_execution.active = owner;

  try {
    return await cell_execution.scope.run(owner, async () => {
      const parent = active_cell.getStore();
      parent?.signal.throwIfAborted();
      const parent_cell_id = parent?.cell_id ?? null;
      const cell_id = session.append("cell_start", { code, call_id, timeout: seconds, parent_cell_id });

      const started = performance.now();
      const timeout_error = () => Object.assign(
        new Error(`Cell ${cell_id} exceeded its ${seconds}s execution timeout; partial effects remain. Inspect before retrying.`),
        { name: "TimeoutError" },
      );
      const controller = new AbortController();
      const frame = {
        cell_id,
        output: "",
        signal: AbortSignal.any([controller.signal, parent?.signal, signal].filter(Boolean)),
      };
      const timer = setTimeout(() => controller.abort(timeout_error()), Math.min(seconds * 1000, 2147483647));

      let status = "completed";
      let error = null;
      let elapsed_seconds;
      const { stdout, stderr } = process;
      const out_write = stdout.write;
      const err_write = stderr.write;
      stdout.write = stderr.write = (chunk, encoding, cb) => {
        frame.output += Buffer.isBuffer(chunk)
          ? chunk.toString(typeof encoding === "string" ? encoding : "utf8")
          : String(chunk);
        const done = typeof encoding === "function" ? encoding : cb;
        if (done) queueMicrotask(done);
        return true;
      };

      try {
        await active_cell.run(frame, () => execute(code));
        frame.signal.throwIfAborted();
        if (performance.now() - started >= seconds * 1000) throw timeout_error();
      } catch (exc) {
        const failure = frame.signal.aborted ? frame.signal.reason : exc;
        const outer_aborted = Boolean(parent?.signal.aborted || signal?.aborted);
        status = outer_aborted ? "interrupted" : "error";
        error = failure?.stack ?? String(failure);
        if (outer_aborted) throw failure;
      } finally {
        clearTimeout(timer);
        stdout.write = out_write;
        stderr.write = err_write;
        elapsed_seconds = (performance.now() - started) / 1000;
        session.append("cell_end", { cell_id, output: frame.output, error, status, elapsed_seconds });
      }

      return { cell_id, parent_cell_id, call_id, code, output: frame.output, error, status, timeout_seconds: seconds, elapsed_seconds };
    });
  } finally {
    cell_execution.active = previous;
  }
};


// Model access: official OpenAI SDK with session-aware recording.
var client = null;
var http_dispatcher = null;

/** Send a Responses API request using current defaults; explicit options override them. */
var request_model = async function request_model(input, options = {}) {
  const { setTimeout: wait_timer } = require("node:timers/promises");
  const timeout_ms = resolve_cell_timeout(request_timeout) * 1000;
  if (!client) {
    const OpenAI = require("openai").default;
    const { fetch: undici_fetch, EnvHttpProxyAgent } = require("undici");
    // Disable undici's 300s headers/body timeouts so long-reasoning calls are bounded by request_timeout.
    http_dispatcher = new EnvHttpProxyAgent({ headersTimeout: 0, bodyTimeout: 0 });
    client = new OpenAI({
      apiKey: process.env.OPENAI_API_KEY,
      baseURL: process.env.OPENAI_BASE_URL || undefined,
      timeout: timeout_ms,
      maxRetries: api_retries,
      fetch: undici_fetch,
      fetchOptions: { dispatcher: http_dispatcher },
    });
  }

  const settings = {
    parallel_tool_calls: false,
    store: false,
    prompt_cache_key: session.records[0].session_id,
    ...model_options,
    instructions: compose_instructions(),
    tools: [cell_tool],
    ...options,
    input,
  };

  for (let retry = 0; ; retry++) {
    const outer = active_cell.getStore()?.signal;
    try {
      return await client.responses.create(settings, { timeout: timeout_ms, maxRetries: api_retries, signal: outer });
    } catch (error) {
      const retryable = error?.status === 499 || error?.status_code === 499 || error?.name === "SyntaxError";
      if (!retryable || retry >= api_retries || outer?.aborted) throw error;
      const raw = error?.headers?.get?.("retry-after") ?? error?.headers?.["retry-after"];
      const retry_after = raw != null ? Number(raw) : NaN;
      const delay = Number.isFinite(retry_after) && retry_after > 0 && retry_after <= 60
        ? retry_after * 1000
        : Math.min(16000, 500 * (2 ** retry));
      await wait_timer(delay, undefined, outer ? { signal: outer } : undefined);
    }
  }
};

/** Record one logical model request and its outcome in `session`. */
var recorded_request = async function recorded_request(items, { attempt = 1 } = {}) {
  const requested_model = model_options.model;
  const raw_reasoning = model_options.reasoning ?? null;
  const reasoning = raw_reasoning && typeof raw_reasoning === "object" ? { ...raw_reasoning } : raw_reasoning;
  const request_id = session.append("model_request", {
    model: requested_model,
    reasoning,
    max_output_tokens: model_options.max_output_tokens ?? null,
    parallel_tool_calls: false,
    input_items: items.length,
    attempt,
  });

  let response;
  try {
    response = await request_model(items, { parallel_tool_calls: false });
  } catch (error) {
    const interrupted = error?.name === "AbortError" || Boolean(active_cell.getStore()?.signal?.aborted);
    session.append("model_request_error", {
      request_id,
      status: interrupted ? "interrupted" : "error",
      error: error?.stack ?? String(error),
    });
    throw error;
  }

  const status = response.status ?? (response.error ? "failed" : "completed");
  const output = Array.isArray(response.output) ? response.output : [];
  const response_id = session.append("model_response", {
    request_id,
    response_id: response.id ?? null,
    model: requested_model,
    response_model: response.model ?? null,
    reasoning,
    status,
    output,
    usage: response.usage ?? null,
    error: response.error ?? null,
    incomplete_details: response.incomplete_details ?? null,
    accepted: status === "completed",
  });
  return { response, response_id };
};


// Context: bounded model-input view over the session log, with explicit reset boundaries.
/** Character-count token heuristic (chars/4) plus fixed image estimate; excludes encrypted reasoning payloads. */
var estimate_tokens = value => {
  let image_tokens = 0;
  const text = JSON.stringify(value, (key, val) => {
    if (key === "encrypted_content") return undefined;
    if (val?.type === "input_image") {
      image_tokens += 1200;
      const { image_url, ...rest } = val;
      return rest;
    }
    return val;
  }) ?? "";
  return Math.ceil(text.length / 4) + image_tokens;
};

/** Read-only input view bound to one Session, with explicit handoff reset. */
var Context = class Context {
  constructor(log) {
    this.log = log;
    this.max_output_chars = 50_000;  // Same view limit as Pi Bench REPL runtimes (MAX_VIEW_CHARS).
  }

  build() {
    const boundary = this.log.records.findLast(r => r.type === "context_reset");
    const items = [];
    if (this.log.resumed) {
      items.push({ role: "developer", content: "This process restored records only; prior live variables are unavailable." });
    }
    if (boundary) {
      const note = boundary.handoff
        || `Fresh context, not a new task. Recover intent and progress from context.log.records.slice(0, ${boundary.id}) and live REPL state before acting.`;
      items.push({ role: "developer", content: `Continuation context; verify against records:\n${note}` });
    }
    return [...items, ...project_messages(this.log, boundary?.first_kept ?? 0, { max_output_chars: this.max_output_chars })];
  }

  reset(handoff = null, { cause_id = null } = {}) {
    if (handoff !== null && typeof handoff !== "string") throw new TypeError("handoff must be text or null");
    const pending = [...pending_calls(this.log, { recovery: false }).values()];
    const first_kept = pending.length ? Math.min(...pending.map(p => p.response_id)) : this.log.records.length;
    return this.log.append("context_reset", {
      handoff,
      first_kept,
      parent_cell_id: active_cell.getStore()?.cell_id ?? null,
      cause_id,
    });
  }

  estimate(items = null) {
    items ??= this.build();
    const last_reset = this.log.records.findLast(r => r.type === "context_reset");
    const last_resp = this.log.records.findLast(
      r => !r.recovery && r.type === "model_response" && r.usage && typeof r.usage === "object",
    );
    if (last_resp && (!last_reset || last_resp.id > last_reset.id)) {
      const input_tokens = last_resp.usage.input_tokens;
      if (is_nonneg_number(input_tokens)) {
        const raw_output = is_accepted_response(last_resp) ? last_resp.usage.output_tokens : 0;
        const output_tokens = is_nonneg_number(raw_output) ? raw_output : 0;
        const added = project_messages(this.log, last_resp.id + 1, { max_output_chars: this.max_output_chars });
        return input_tokens + output_tokens + (added.length ? estimate_tokens(added) : 0);
      }
    }
    return estimate_tokens([compose_instructions(), cell_tool, items]);
  }
};


// Agent loop: single step, normal budget loop, and simple independent recovery.
var is_fatal_error = error =>
  error?.name === "AbortError"
  || Boolean(active_cell.getStore()?.signal?.aborted)
  || [401, 403, 404].includes(error?.status ?? error?.status_code);

/** Run one model step: execute returned run_cell calls or finish on a nonblank reply. */
var agent_step = async function agent_step(items) {
  let response_id = null;
  try {
    let calls = [];
    for (let attempt = 0; attempt < 3; attempt++) {
      let response;
      ({ response, response_id } = await recorded_request(items, { attempt: attempt + 1 }));
      const status = response.status ?? (response.error ? "failed" : "completed");
      const output = Array.isArray(response.output) ? response.output : [];

      let code = null;
      let reason = null;
      let retry_reason = status;
      let retryable = false;

      if (status === "completed") {
        let refused = false;
        let has_reply = false;
        for (const item of output) {
          if (item.type !== "message") continue;
          for (const part of item.content ?? []) {
            if (part.type === "output_text") {
              console_write(`${part.text}\n`);
              has_reply = has_reply || Boolean(part.text.trim());
            } else if (part.type === "refusal") {
              console_write(`${part.refusal}\n`);
              refused = true;
            }
          }
        }
        if (refused) throw new Error("Model refused the request");
        calls = output.filter(item => item.type === "function_call");
        if (calls.length) break;
        if (has_reply) return "completed";
        const reminder = {
          role: "developer",
          content: "No tool call or nonblank reply was returned. Continue through run_cell, or return a final reply without tool calls when done.",
        };
        items = [...items, ...session.records[response_id].output, reminder];
        reason = "No tool call or nonblank reply";
        retry_reason = "no_tool_calls";
        retryable = true;
      } else {
        code = response.error?.code ?? null;
        reason = response.error?.message ?? response.incomplete_details?.reason ?? null;
        retryable = status === "incomplete" || (
          status === "failed"
          && [null, "server_error", "rate_limit_exceeded", "timeout", "request_timeout", "overloaded"].includes(code)
        );
      }

      if (!retryable || attempt === 2) {
        throw new Error(`Model response ${status} (${code ?? "unspecified"}): ${reason ?? "No details"}`);
      }
      const delay = status === "failed" ? 2 ** attempt : 0;
      session.append("model_retry", {
        response_id: response.id ?? null,
        attempt: attempt + 2,
        reason: retry_reason,
        error_code: code,
        delay_seconds: delay,
      });
      if (delay) {
        const { setTimeout: wait_timer } = require("node:timers/promises");
        const signal = active_cell.getStore()?.signal;
        await wait_timer(delay * 1000, undefined, signal ? { signal } : undefined);
      }
    }

    for (const call of calls) {
      let code, timeout;
      try {
        if (call.name !== "run_cell") throw new Error(`Unknown tool: ${call.name}`);
        const args = JSON.parse(call.arguments);
        if (!args || typeof args !== "object" || Array.isArray(args) || Object.keys(args).some(k => k !== "code" && k !== "timeout")) {
          throw new Error("arguments must be an object with code and optional timeout");
        }
        if (typeof args.code !== "string" || !args.code.trim()) throw new Error("code must be a non-empty string");
        code = args.code;
        timeout = resolve_cell_timeout(args.timeout ?? cell_timeout);
      } catch (error) {
        session.append("tool_error", { call_id: call.call_id, response_id, error: error?.message ?? String(error) });
        continue;
      }
      await run_cell(code, { timeout, call_id: call.call_id });
    }
    return "continue";
  } finally {
    if (response_id !== null) repair_pending(session, response_id);
  }
};

/** Normal work loop: check context budget, warn near limit, and advance one step at a time. */
var agent_loop = async function agent_loop() {
  while (true) {
    const items = context.build();
    const tokens = context.estimate(items);
    if (
      !is_nonneg_number(context_window)
      || !is_nonneg_number(context_reserve_tokens)
      || context_window <= 0
      || context_reserve_tokens <= 0
      || context_reserve_tokens >= context_window
      || tokens > context_window
    ) {
      throw new Error("Context exceeds the input budget. Start fresh context with context.reset(handoff) before continuing work.");
    }

    if (tokens > context_window - context_reserve_tokens) {
      const warning = {
        role: "developer",
        content: "Context is near its input budget. Write a concise handoff and call context.reset(handoff) when appropriate; no automatic summary is generated.",
      };
      if (tokens + estimate_tokens([warning]) > context_window) {
        throw new Error("Context including guidance exceeds the input budget");
      }
      items.push(warning);
    }

    if ((await agent_step(items)) !== "continue") return;
  }
};

/** Repair the agent in a fresh recovery context; fall back to context reset if recovery fails. */
var recover = async function recover(reason) {
  in_recovery = true;
  const start = session.records.length;
  const note =
    `Recovery mode. Full failure: session.records[${start}].reason. `
    + `Reason (may be truncated): ${String(reason).slice(-1000)}\n`
    + `You share the same live REPL and session. Original task and progress are in session.records.slice(0, ${start}). `
    + "Live variables and functions survive the mode change; inspect relevant state with console.log as needed. "
    + "Read history in small chunks and inspect current state before acting. Repair or roll back the fault "
    + "(or call context.reset(handoff) if context exceeded budget). Do not redo completed task work here "
    + "or call agent_loop during repair. Return a brief reply without tool calls when ready to resume.";
  session.append("mode", { name: "recovery", reason, content: note });
  try {
    while (true) {
      const items = [{ role: "developer", content: note }, ...project_messages(session, start + 1, { recovery: true })];
      if ((await agent_step(items)) !== "continue") return "completed";
    }
  } catch (error) {
    if (is_fatal_error(error)) throw error;
    const failure = session.append("recovery_error", {
      recovery: start,
      reason,
      recovery_error: error?.stack ?? String(error),
    });
    context = new Context(session);
    context.reset(
      `Recovery failed; use this fresh context to repair and continue the original task. `
      + `Failure details: session.records[${failure}]. Prior task and progress precede record ${start}. `
      + "The REPL and external effects are unchanged. Inspect history and live state before acting; do not repeat completed effects.",
      { cause_id: failure },
    );
    return "failed";
  } finally {
    in_recovery = false;
  }
};


var console_write = process.stdout.write.bind(process.stdout); // Captured before run_cell redirects stdout.


// Conversation entry: user input, recovery retry budget, and reader/client lifetime.
var run_agent = async function run_agent(user_input = null, { interactive = false } = {}) {
  let reader = null;
  let input_lines = null;
  const read_line = async prompt => {
    if (!reader) {
      const { createInterface } = require("node:readline");
      reader = createInterface({
        input: process.stdin,
        output: process.stdout,
        terminal: Boolean(process.stdin.isTTY),
        crlfDelay: Infinity,
      });
      input_lines = reader[Symbol.asyncIterator]();
    }
    if (prompt) console_write(prompt);
    const line = await input_lines.next();
    return line.done ? null : line.value;
  };
  try {
    while (true) {
      if (user_input === null) user_input = await read_line("You: ");
      if (user_input === null) return;

      if (user_input.trim()) {
        session.append("message", { message: { role: "user", content: user_input } });
        let failed_repairs = 0;
        while (true) {
          try {
            await agent_loop();
            break;
          } catch (error) {
            if (is_fatal_error(error)) {
              if (interactive && error?.name !== "AbortError" && !active_cell.getStore()?.signal?.aborted) {
                console_write(`Stopped: ${error.message}\n`);
                break;
              }
              throw error;
            }
            if (failed_repairs >= 2) {
              session.append("model_stop", { reason: "repeated_recovery_failure", error: error?.stack ?? String(error) });
              const stop = new Error("Work failed again after two failed recoveries", { cause: error });
              if (interactive) {
                console_write(`Stopped: ${stop.message}\n`);
                break;
              }
              throw stop;
            }
            const outcome = await recover(error?.stack ?? String(error));
            failed_repairs = outcome === "failed" ? failed_repairs + 1 : 0;
          }
        }
      }

      if (!interactive) return;
      user_input = null;
    }
  } finally {
    reader?.close();
    if (http_dispatcher) {
      await http_dispatcher.close().catch(() => {});
      http_dispatcher = null;
      client = null;
    }
  }
};


// Initialize agent state once, after all definitions are available.
var session_path = process.env.FIBONA_SESSION ?? require("node:path").join(
  require("node:os").homedir(),
  ".local/state/fibona/sessions",
  `${require("node:crypto").randomUUID()}.jsonl`,
);
var session = new Session(session_path);
var context = new Context(session);

for (const cell of session.cells.reverse()) {
  if (cell.status === "running") {
    session.append("cell_end", {
      cell_id: cell.cell_id,
      output: "",
      status: "interrupted",
      error: "Process stopped; effects unknown. Inspect before retrying.",
    });
  }
}

repair_pending();
session.append("source", { code: In.at(-1) });
await run_agent(null, { interactive: true });
