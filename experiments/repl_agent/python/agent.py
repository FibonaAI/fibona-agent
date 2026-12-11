"""Cell 0: the complete editable agent. Executed as source, never imported by the host."""

import asyncio as asyncio  # Expose to task cells; internal callers bind their own imports.
import json
import os
import sys
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

# Let native input() edit whole Unicode characters instead of terminal bytes.
try:
    import readline  # noqa: F401 -- importing installs Python's terminal input hook.
except ImportError:
    pass


def is_nonneg_number(value):
    import math

    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


# Defaults match GPT-6 Astra; requests read these live, explicit options override them.
model_options = {
    "model": os.getenv("FIBONA_MODEL", "gpt-6-astra"),
    "max_output_tokens": int(os.getenv("FIBONA_MAX_OUTPUT_TOKENS", "128000")),
    "reasoning": {"effort": os.getenv("FIBONA_REASONING_EFFORT", "medium")},
    "include": ["reasoning.encrypted_content"],
}
context_window = int(os.getenv("FIBONA_CONTEXT_TOKENS", "1050000"))
context_reserve_tokens = int(os.getenv("FIBONA_CONTEXT_RESERVE_TOKENS", "16384"))

if os.getenv("FIBONA_EXTRA_BODY"):
    model_options["extra_body"] = json.loads(os.environ["FIBONA_EXTRA_BODY"])
    if not isinstance(model_options["extra_body"], dict):
        raise ValueError("FIBONA_EXTRA_BODY must be a JSON object")

if not (
    context_window > 0
    and model_options["max_output_tokens"] > 0
    and 0 < context_reserve_tokens < context_window
):
    raise ValueError("Require positive output/reserve limits with reserve smaller than context window")

if not os.getenv("OPENAI_API_KEY"):
    raise RuntimeError("OPENAI_API_KEY is required; set it in .env or the environment")

api_retries = int(os.getenv("FIBONA_API_RETRIES", "2"))
if api_retries < 0:
    raise ValueError("FIBONA_API_RETRIES must not be negative")

request_timeout = 600  # Seconds per model HTTP request.
cell_timeout = 300  # Default seconds per recorded cell.


# Named sections composed for every request; edits affect future requests.
instructions = {
    "Identity": "You are fibona agent, an agent that can understand and modify itself in real time to achieve self-evolution.",
    "Work": "Understand the user's task and goals, and do your utmost to complete them autonomously.",
    "Environment": """Your code runs in a persistent Python REPL. run_cell is your only tool, used to execute code in this REPL.

You and run_cell share the same REPL environment. You can inspect the code in the REPL to understand yourself, and redefine or replace your own code to iterate on yourself. Be careful, because changes can break your code and prevent you from continuing.

The REPL runs in an isolated Python (`sys.executable`) containing only the standard library and the agent's own dependencies. The REPL environment is isolated from the task environment; you can install packages into it for use inside the REPL.

Subprocesses use the task environment by default; its setup and dependencies depend on the specific task.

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

Cell output (print) automatically enters the context instead of being shown to the user.""",
    "Self-iteration": """Compare your expectations with actual outcomes, identify differences, reflect proactively, collect and analyze historical behavior, expand your capabilities and tools, and modify and iterate on yourself.

Redefinitions in the REPL take effect immediately: dynamic lookups use the new definitions, while active calls and saved old references remain unchanged. Preserve working definitions and necessary state before making changes. After replacement, verify through actual callers; if verification fails, restore them within the same cell rather than relying on the broken capability to roll back.""",
    "Recovery mode": """When a failure prevents normal mode from continuing, the agent enters recovery mode.

Recovery mode uses the same REPL and shares basic capabilities such as instructions, run_cell, and session, but uses an independent context. Its goal is to restore normal-mode operation.""",
}


def compose_instructions():
    return "\n\n".join(f"# {title}\n{body}" for title, body in instructions.items() if body)


# Session: append-only JSONL history; views are derived, never persisted separately.
in_recovery = False


def is_accepted_response(record):
    return record["type"] == "model_response" and record.get("accepted", True) and record.get("status") == "completed"


class Session:
    """Append-only JSONL log of session facts."""

    def __init__(self, path=None):
        import json
        from pathlib import Path
        from uuid import uuid4

        self.path = Path(path).expanduser() if path else None
        self.records = []
        self.resumed = False

        if self.path and self.path.exists():
            offset = 0
            lines = self.path.read_bytes().splitlines(keepends=True)
            for index, line in enumerate(lines):
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    if not self.records or index != len(lines) - 1 or line.endswith(b"\n"):
                        raise ValueError("Invalid session log; expected version 4 JSONL") from None
                    with self.path.open("r+b") as file:
                        file.truncate(offset)
                    break
                if not isinstance(record, dict) or not isinstance(record.get("type"), str):
                    raise ValueError("Invalid session record; expected version 4 JSONL")
                self.records.append(record)
                offset += len(line)
                if not line.endswith(b"\n"):
                    with self.path.open("ab") as file:
                        file.write(b"\n")
            if self.records and (self.records[0].get("type") != "session" or self.records[0].get("version") != 4):
                raise ValueError("Unsupported session log; expected version 4 JSONL")
            self.resumed = bool(self.records)

        if not self.records:
            self.append("session", version=4, session_id=uuid4().hex)

    def append(self, record_type, **data):
        import json
        import os
        from datetime import UTC, datetime

        record = {**data, "id": len(self.records), "type": record_type, "time": datetime.now(UTC).isoformat()}
        if in_recovery and record_type != "context_reset":
            record["recovery"] = True

        payload = (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8", "backslashreplace")
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "wb") as file:
                if file.write(payload) != len(payload):
                    raise OSError("Short session write")

        self.records.append(record)
        return record["id"]

    @property
    def messages(self):
        return [
            item
            for r in self.records
            for item in ([r["message"]] if r["type"] == "message" else r["output"] if is_accepted_response(r) else [])
        ]

    @property
    def cells(self):
        cells = {}
        for r in self.records:
            if r["type"] == "cell_start":
                cells[r["id"]] = {
                    "cell_id": r["id"],
                    "parent_cell_id": r.get("parent_cell_id"),
                    "call_id": r.get("call_id"),
                    "code": r["code"],
                    "output": "",
                    "error": None,
                    "status": "running",
                    "timeout_seconds": r.get("timeout"),
                    "elapsed_seconds": None,
                }
            elif r["type"] == "cell_end" and r["cell_id"] in cells:
                cells[r["cell_id"]].update(
                    output=r["output"], error=r["error"], status=r["status"], elapsed_seconds=r.get("elapsed_seconds")
                )
        return list(cells.values())

    @property
    def usage(self):
        return [
            {"response_id": r["id"], **r["usage"]}
            for r in self.records
            if r["type"] == "model_response" and r.get("usage")
        ]


# History projection and interrupted-call repair.
def project_messages(log, start=0, *, max_output_chars=None, recovery=False):
    """Project session records from `start` into Responses API input items."""
    import json

    messages = []
    records = log.records
    for record in records[start:]:
        if bool(record.get("recovery")) != recovery:
            continue
        kind = record["type"]
        if kind == "message":
            messages.append(record["message"])
        elif is_accepted_response(record):
            messages.extend(record["output"])
        elif kind in ("cell_end", "tool_error"):
            call_id = records[record["cell_id"]].get("call_id") if kind == "cell_end" else record.get("call_id")
            if call_id is None:
                continue
            if kind == "cell_end":
                result = {
                    "cell_id": record["cell_id"],
                    "output": record["output"],
                    "error": record["error"],
                    "status": record["status"],
                    "timeout_seconds": records[record["cell_id"]].get("timeout"),
                    "elapsed_seconds": record.get("elapsed_seconds"),
                }
            else:
                result = {"error": record["error"]}

            for key in ("output", "error"):
                value = result.get(key)
                if max_output_chars and isinstance(value, str) and len(value) > max_output_chars:
                    half = max_output_chars // 2
                    result[key] = (
                        f"{value[:half]}\n[Shortened; full {key}: session.records[{record['id']}]['{key}']]\n{value[-half:]}"
                    )
            messages.append(
                {"type": "function_call_output", "call_id": call_id, "output": json.dumps(result, ensure_ascii=False)}
            )
    return messages


def pending_calls(log, *, recovery=None):
    """Map unfinished function_call IDs to their response_id and optional cell_id."""
    pending = {}
    records = log.records
    for record in records:
        if recovery is not None and bool(record.get("recovery")) != recovery:
            continue
        kind = record["type"]
        if is_accepted_response(record):
            for item in record["output"]:
                if item.get("type") == "function_call":
                    pending[item["call_id"]] = {"response_id": record["id"], "cell_id": None}
        elif kind == "cell_start" and record.get("call_id") in pending:
            pending[record["call_id"]]["cell_id"] = record["id"]
        elif kind == "cell_end":
            pending.pop(records[record["cell_id"]].get("call_id"), None)
        elif kind == "tool_error":
            pending.pop(record.get("call_id"), None)
    return pending


def repair_pending(log=None, response_id=None):
    """Close interrupted tool calls without replaying their side effects."""
    log = session if log is None else log
    current = active_cell.get()
    error = "Execution interrupted; effects unknown. Inspect before retrying."
    for call_id, pending in pending_calls(log).items():
        if pending["cell_id"] is not None and pending["cell_id"] == current:
            continue
        if response_id is not None and pending["response_id"] != response_id:
            continue
        if pending["cell_id"] is None:
            log.append("tool_error", call_id=call_id, response_id=pending["response_id"], error=error)
        else:
            log.append("cell_end", cell_id=pending["cell_id"], status="interrupted", output="", error=error)


# Cell execution: the only model-facing tool; other capabilities are ordinary Python.
cell_tool = {
    "type": "function",
    "name": "run_cell",
    "description": (
        "Execute Python with top-level await in the persistent REPL. "
        "Print observations explicitly; trailing expression values are not captured. "
        "Await nested cells sequentially, never concurrently. "
        "Returns captured output or a traceback."
    ),
    "strict": True,
    "parameters": {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "timeout": {
                "type": ["number", "null"],
                "description": "Positive cell budget in seconds; null uses cell_timeout (initially 300).",
            },
        },
        "required": ["code", "timeout"],
        "additionalProperties": False,
    },
}

execute = run_cell  # noqa: F821 -- retain the REPL's raw execution capability.
cell_owner = None
active_cell = ContextVar("active_cell", default=None)


@asynccontextmanager
async def own_cell():
    import asyncio

    global cell_owner
    task = asyncio.current_task()
    if cell_owner is not None and cell_owner is not task:
        raise RuntimeError("Concurrent cells are not supported; await run_cell directly")
    previous = cell_owner
    cell_owner = task
    try:
        yield
    finally:
        cell_owner = previous


def resolve_cell_timeout(value):
    import math

    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("Cell timeout must be a finite positive number of seconds")
    return float(value)


@asynccontextmanager
async def cell_execution_timeout(seconds, cell_id):
    """Bound async waits and, on Unix main thread, interruptible synchronous code via SIGALRM."""
    import asyncio
    import signal
    import threading
    import time

    use_alarm = hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread()
    prev_timer = (0, 0)
    prev_handler = None
    started = time.monotonic()
    if use_alarm:
        prev_timer = signal.getitimer(signal.ITIMER_REAL)
        prev_handler = signal.getsignal(signal.SIGALRM)
        use_alarm = not prev_timer[0] or seconds < prev_timer[0]

    def timeout_error():
        return TimeoutError(
            f"Cell {cell_id} exceeded its {seconds:g}s execution timeout; partial effects remain. Inspect before retrying."
        )

    deadline = asyncio.timeout(seconds)
    try:
        if use_alarm:

            def on_alarm(signum, frame):
                raise timeout_error()

            signal.signal(signal.SIGALRM, on_alarm)
            signal.setitimer(signal.ITIMER_REAL, seconds)
        async with deadline:
            yield
    except TimeoutError as error:
        if deadline.expired():
            raise timeout_error() from error
        raise
    finally:
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, prev_handler)
            if prev_timer[0]:
                signal.setitimer(
                    signal.ITIMER_REAL, max(1e-6, prev_timer[0] - (time.monotonic() - started)), prev_timer[1]
                )


async def run_cell(code, *, timeout=None, call_id=None):
    """Execute and record code in the persistent REPL with output capture and timeout handling."""
    import io
    import time
    import traceback
    from contextlib import redirect_stderr, redirect_stdout

    if not isinstance(code, str) or not code.strip():
        raise ValueError("code must be a non-empty string")
    seconds = resolve_cell_timeout(cell_timeout if timeout is None else timeout)

    async with own_cell():
        parent_id = active_cell.get()
        cell_id = session.append("cell_start", code=code, call_id=call_id, timeout=seconds, parent_cell_id=parent_id)
        token = active_cell.set(cell_id)
        output = io.StringIO()
        status = "completed"
        error = None
        started = time.monotonic()
        try:
            with redirect_stdout(output), redirect_stderr(output):
                async with cell_execution_timeout(seconds, cell_id):
                    await execute(code)
        except BaseException as exc:
            interrupted = not isinstance(exc, (Exception, SystemExit))
            status = "interrupted" if interrupted else "error"
            error = traceback.format_exc()
            if interrupted:
                raise
        finally:
            try:
                elapsed = time.monotonic() - started
                session.append(
                    "cell_end",
                    cell_id=cell_id,
                    output=output.getvalue(),
                    error=error,
                    status=status,
                    elapsed_seconds=elapsed,
                )
            finally:
                active_cell.reset(token)

        return {
            "cell_id": cell_id,
            "parent_cell_id": parent_id,
            "call_id": call_id,
            "code": code,
            "output": output.getvalue(),
            "error": error,
            "status": status,
            "timeout_seconds": seconds,
            "elapsed_seconds": elapsed,
        }


# Model access: official OpenAI SDK with session-aware recording.
def dump_model(value, **kwargs):
    return value.model_dump(mode="json", **kwargs) if hasattr(value, "model_dump") else value


async def request_model(input, **options):
    """Send a Responses API request using current defaults; explicit options override them."""
    import asyncio
    import json
    import math

    from openai import AsyncOpenAI

    global client
    timeout = resolve_cell_timeout(request_timeout)
    if client is None:
        client = AsyncOpenAI(timeout=timeout, max_retries=api_retries)

    settings = {
        "parallel_tool_calls": False,
        "store": False,
        "prompt_cache_key": session.records[0]["session_id"],
        **model_options,
        "instructions": compose_instructions(),
        "tools": [cell_tool],
    }
    target = (
        client.with_options(timeout=timeout, max_retries=api_retries) if hasattr(client, "with_options") else client
    )

    for retry in range(api_retries + 1):
        try:
            return await target.responses.create(input=input, **(settings | options))
        except Exception as error:
            retryable = getattr(error, "status_code", None) == 499 or isinstance(error, json.JSONDecodeError)
            if not retryable or retry >= api_retries:
                raise
            headers = getattr(getattr(error, "response", None), "headers", None)
            try:
                retry_after = float(headers.get("retry-after")) if headers and headers.get("retry-after") else None
            except (TypeError, ValueError):
                retry_after = None
            delay = (
                retry_after
                if retry_after is not None and math.isfinite(retry_after) and 0 < retry_after <= 60
                else min(16, 0.5 * (2**retry))
            )
            await asyncio.sleep(delay)


async def recorded_request(items, *, attempt=1):
    """Record one logical model request and its outcome in `session`."""
    import traceback

    requested_model = model_options["model"]
    raw_reasoning = model_options.get("reasoning")
    reasoning = dict(raw_reasoning) if isinstance(raw_reasoning, dict) else raw_reasoning
    request_id = session.append(
        "model_request",
        model=requested_model,
        reasoning=reasoning,
        max_output_tokens=model_options.get("max_output_tokens"),
        parallel_tool_calls=False,
        input_items=len(items),
        attempt=attempt,
    )
    try:
        response = await request_model(items, parallel_tool_calls=False)
    except BaseException as error:
        session.append(
            "model_request_error",
            request_id=request_id,
            status="error" if isinstance(error, Exception) else "interrupted",
            error=traceback.format_exc(),
        )
        raise

    usage = getattr(response, "usage", None)
    error = getattr(response, "error", None)
    raw_status = getattr(response, "status", None)
    status = ("failed" if error else "completed") if raw_status is None else raw_status
    raw_output = getattr(response, "output", None)
    output = [dump_model(item, exclude_none=True) for item in raw_output] if isinstance(raw_output, list) else []
    details = getattr(response, "incomplete_details", None)
    response_id = session.append(
        "model_response",
        request_id=request_id,
        response_id=getattr(response, "id", None),
        model=requested_model,
        response_model=getattr(response, "model", None),
        reasoning=reasoning,
        status=status,
        output=output,
        usage=dump_model(usage) if usage is not None else None,
        error=dump_model(error) if error else None,
        incomplete_details=dump_model(details) if details else None,
        accepted=(status == "completed"),
    )
    return response, response_id


# Context: bounded model-input view over the session log, with explicit reset boundaries.
def estimate_tokens(value):
    """Character-count token heuristic (chars/4) plus fixed image estimate; excludes encrypted reasoning payloads."""
    import json

    image_tokens = 0

    def strip(item):
        nonlocal image_tokens
        if isinstance(item, dict):
            is_image = item.get("type") == "input_image"
            if is_image:
                image_tokens += 1200
            return {
                k: strip(v) for k, v in item.items() if k != "encrypted_content" and not (is_image and k == "image_url")
            }
        return [strip(v) for v in item] if isinstance(item, list) else item

    return (len(json.dumps(strip(value), ensure_ascii=False, separators=(",", ":"))) + 3) // 4 + image_tokens


class Context:
    """Read-only input view bound to one Session, with explicit handoff reset."""

    def __init__(self, log):
        self.log = log
        self.max_output_chars = 50_000  # Same view limit as Pi Bench REPL runtimes (MAX_VIEW_CHARS).

    def build(self):
        boundary = next((r for r in reversed(self.log.records) if r["type"] == "context_reset"), None)
        items = []
        if self.log.resumed:
            items.append(
                {
                    "role": "developer",
                    "content": "This process restored records only; prior live variables are unavailable.",
                }
            )
        if boundary:
            note = boundary.get("handoff") or (
                f"Fresh context, not a new task. Recover intent and progress from "
                f"context.log.records[:{boundary['id']}] and live REPL state before acting."
            )
            items.append({"role": "developer", "content": "Continuation context; verify against records:\n" + note})
        start = boundary["first_kept"] if boundary else 0
        return [*items, *project_messages(self.log, start, max_output_chars=self.max_output_chars)]

    def reset(self, handoff=None, *, cause_id=None):
        if handoff is not None and not isinstance(handoff, str):
            raise TypeError("handoff must be text or None")
        pending = pending_calls(self.log, recovery=False).values()
        first_kept = min((p["response_id"] for p in pending), default=len(self.log.records))
        return self.log.append(
            "context_reset", first_kept=first_kept, handoff=handoff, cause_id=cause_id, parent_cell_id=active_cell.get()
        )

    def estimate(self, items=None):
        if items is None:
            items = self.build()
        last_reset = next((r for r in reversed(self.log.records) if r["type"] == "context_reset"), None)
        last_resp = next(
            (
                r
                for r in reversed(self.log.records)
                if not r.get("recovery") and r["type"] == "model_response" and isinstance(r.get("usage"), dict)
            ),
            None,
        )
        if last_resp is not None and (last_reset is None or last_resp["id"] > last_reset["id"]):
            input_tokens = last_resp["usage"].get("input_tokens")
            if is_nonneg_number(input_tokens):
                raw_output = last_resp["usage"].get("output_tokens") if is_accepted_response(last_resp) else 0
                output_tokens = raw_output if is_nonneg_number(raw_output) else 0
                added = project_messages(self.log, last_resp["id"] + 1, max_output_chars=self.max_output_chars)
                return input_tokens + output_tokens + (estimate_tokens(added) if added else 0)
        return estimate_tokens([compose_instructions(), cell_tool, items])


# Agent loop: single step, normal budget loop, and simple independent recovery.
def is_fatal_error(error):
    return not isinstance(error, Exception) or getattr(error, "status_code", None) in (401, 403, 404)


async def agent_step(items):
    """Run one model step: execute returned run_cell calls or finish on a nonblank reply."""
    import asyncio
    import json

    response_id = None
    try:
        calls = []
        for attempt in range(3):
            response, response_id = await recorded_request(items, attempt=attempt + 1)
            raw_status = getattr(response, "status", None)
            status = (
                ("failed" if getattr(response, "error", None) else "completed") if raw_status is None else raw_status
            )

            if status == "completed":
                refused = False
                has_reply = False
                for item in response.output:
                    if item.type == "message":
                        for part in item.content:
                            if part.type == "output_text":
                                print(part.text, file=console, flush=True)
                                has_reply = has_reply or bool(part.text.strip())
                            elif part.type == "refusal":
                                print(part.refusal, file=console, flush=True)
                                refused = True
                if refused:
                    raise RuntimeError("Model refused the request")
                calls = [item for item in response.output if item.type == "function_call"]
                if calls:
                    break
                if has_reply:
                    return "completed"
                reminder = {
                    "role": "developer",
                    "content": (
                        "No tool call or nonblank reply was returned. "
                        "Continue through run_cell, or return a final reply without tool calls when done."
                    ),
                }
                items = [*items, *session.records[response_id]["output"], reminder]
                code = None
                reason = "No tool call or nonblank reply"
                retry_reason = "no_tool_calls"
                retryable = True
            else:
                error = getattr(response, "error", None)
                details = getattr(response, "incomplete_details", None)
                code = getattr(error, "code", None)
                reason = getattr(error, "message", None) or getattr(details, "reason", None)
                retry_reason = status
                retryable = status == "incomplete" or (
                    status == "failed"
                    and code
                    in {None, "server_error", "rate_limit_exceeded", "timeout", "request_timeout", "overloaded"}
                )

            if not retryable or attempt == 2:
                raise RuntimeError(f"Model response {status} ({code or 'unspecified'}): {reason or 'No details'}")
            delay = 2**attempt if status == "failed" else 0
            session.append(
                "model_retry",
                response_id=getattr(response, "id", None),
                attempt=attempt + 2,
                reason=retry_reason,
                error_code=code,
                delay_seconds=delay,
            )
            if delay:
                await asyncio.sleep(delay)

        for call in calls:
            try:
                if call.name != "run_cell":
                    raise ValueError(f"Unknown tool: {call.name}")
                args = json.loads(call.arguments)
                if not isinstance(args, dict) or set(args) - {"code", "timeout"}:
                    raise ValueError("arguments must be an object with code and optional timeout")
                code = args["code"]
                if not isinstance(code, str) or not code.strip():
                    raise ValueError("code must be a non-empty string")
                timeout = resolve_cell_timeout(cell_timeout if args.get("timeout") is None else args.get("timeout"))
            except (ValueError, KeyError, TypeError) as error:
                session.append("tool_error", call_id=call.call_id, response_id=response_id, error=str(error))
                continue
            await run_cell(code, timeout=timeout, call_id=call.call_id)
        return "continue"
    finally:
        if response_id is not None:
            repair_pending(session, response_id)


async def agent_loop():
    """Normal work loop: check context budget, warn near limit, and advance one step at a time."""
    while True:
        items = context.build()
        tokens = context.estimate(items)
        if (
            not is_nonneg_number(context_window)
            or not is_nonneg_number(context_reserve_tokens)
            or context_window <= 0
            or context_reserve_tokens <= 0
            or context_reserve_tokens >= context_window
            or tokens > context_window
        ):
            raise RuntimeError(
                "Context exceeds the input budget. Start fresh context with context.reset(handoff=...) before continuing work."
            )

        if tokens > context_window - context_reserve_tokens:
            warning = {
                "role": "developer",
                "content": "Context is near its input budget. Write a concise handoff and call context.reset(handoff=...) when appropriate; no automatic summary is generated.",
            }
            if tokens + estimate_tokens([warning]) > context_window:
                raise RuntimeError("Context including guidance exceeds the input budget")
            items.append(warning)

        if await agent_step(items) != "continue":
            return


async def recover(reason):
    """Repair the agent in a fresh recovery context; fall back to context reset if recovery fails."""
    import traceback

    global context, in_recovery
    in_recovery = True
    start = len(session.records)
    note = (
        f"Recovery mode. Full failure: session.records[{start}]['reason']. "
        f"Reason (may be truncated): {reason[-1000:]}\n"
        f"You share the same live REPL and session. Original task and progress are in session.records[:{start}]. "
        "Live variables and functions survive the mode change; inspect relevant state with print as needed. "
        "Read history in small chunks and inspect current state before acting. Repair or roll back the fault "
        "(or call context.reset(handoff=...) if context exceeded budget). Do not redo completed task work here "
        "or call agent_loop during repair. Return a brief reply without tool calls when ready to resume."
    )
    session.append("mode", name="recovery", reason=reason, content=note)
    try:
        while True:
            items = [{"role": "developer", "content": note}, *project_messages(session, start + 1, recovery=True)]
            if await agent_step(items) != "continue":
                return "completed"
    except BaseException as error:
        if is_fatal_error(error):
            raise
        failure = session.append("recovery_error", recovery=start, reason=reason, recovery_error=traceback.format_exc())
        context = Context(session)
        context.reset(
            handoff=(
                f"Recovery failed; use this fresh context to repair and continue the original task. "
                f"Failure details: session.records[{failure}]. Prior task and progress precede record {start}. "
                "The REPL and external effects are unchanged. Inspect history and live state before acting; do not repeat completed effects."
            ),
            cause_id=failure,
        )
        return "failed"
    finally:
        in_recovery = False


console = sys.stdout  # Captured before any run_cell redirects stdout.


# Conversation entry: user input, recovery retry budget, and client lifetime.
async def run_agent(user_input=None, *, interactive=False):
    import traceback

    global client
    try:
        while True:
            if user_input is None:
                try:
                    user_input = input("You: ")
                except EOFError:
                    return

            if user_input.strip():
                session.append("message", message={"role": "user", "content": user_input})
                failed_repairs = 0
                while True:
                    try:
                        await agent_loop()
                        break
                    except BaseException as error:
                        if is_fatal_error(error):
                            if interactive and isinstance(error, Exception):
                                print(f"Stopped: {error}", file=console, flush=True)
                                break
                            raise
                        if failed_repairs >= 2:
                            session.append(
                                "model_stop", reason="repeated_recovery_failure", error=traceback.format_exc()
                            )
                            stop = RuntimeError("Work failed again after two failed recoveries")
                            if interactive:
                                print(f"Stopped: {stop}", file=console, flush=True)
                                break
                            raise stop from error
                        outcome = await recover(traceback.format_exc())
                        failed_repairs = failed_repairs + 1 if outcome == "failed" else 0

            if not interactive:
                return
            user_input = None
    finally:
        if client is not None:
            await client.close()
            client = None


# Initialize agent state once, after all definitions are available.
session_path = os.getenv("FIBONA_SESSION", str(Path.home() / ".local/state/fibona/sessions" / f"{uuid4().hex}.jsonl"))
session = Session(session_path)
context = Context(session)

for cell in reversed(session.cells):
    if cell["status"] == "running":
        session.append(
            "cell_end",
            cell_id=cell["cell_id"],
            output="",
            status="interrupted",
            error="Process stopped; effects unknown. Inspect before retrying.",
        )

repair_pending()
session.append("source", code=In[-1])  # noqa: F821 -- agent snapshot from native REPL history.
client = None
await run_agent(interactive=True)  # noqa: F704
