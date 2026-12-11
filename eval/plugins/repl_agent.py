"""Run the checkout's experimental Python and Node.js REPL agents through the standard eval job lifecycle."""

import asyncio
import hashlib
import json
import os
import platform
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from uuid import uuid4

from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, with_prompt_template
from harbor.models.trajectories.final_metrics import FinalMetrics
from harbor.utils.trajectory_utils import format_trajectory_json
from plugins.repl_trajectory import convert
from steps.config import ModelSettings

SOURCE = Path(__file__).resolve().parents[2] / "experiments/repl_agent"
PYTHON_PROCESS_RUNNER = Path(__file__).resolve().parent / "repl_process_runner.py"
NODE_PROCESS_RUNNER = Path(__file__).resolve().parent / "repl_process_runner.mjs"
REMOTE_PYTHON_RUNNER = "/installed-agent/repl-agent-runner.py"
REMOTE_NODE_RUNNER = "/installed-agent/repl-agent-runner.mjs"
PYTHON_REPL_VENV = "/installed-agent/python-venv"
NODE_REPL_ENV = "/installed-agent/node-repl-env"
ENTRY = "await run_agent(interactive=True)  # noqa: F704"
NODE_ENTRY = "await run_agent(null, { interactive: true });"

# Pinned private Node.js for NodeReplAgent, installed without touching PATH. `prepare_node_dist` stages the
# tarball and an offline npm cache under eval/dist/node (mounted as /opt/fibona/dist/node); install falls back
# to nodejs.org and the npm registry when they are absent.
NODE_DIR = "/installed-agent/node"
NODE_BIN = f"{NODE_DIR}/bin/node"
NODE_VERSION = "24.22.3"
NODE_SHA256 = {
    "x64": "061ec3e3062115705b56b51fa9cc330ab50d34b6969387d4e4b1a50c6809acc2",
    "arm64": "261af2af250dfd7e9f25cf151d1b2713a0adf8f10a9ad116c4947f68627affe8",
}
NODE_NPM_CACHE = "repl-node-npm-cache.tar.gz"
OFFLINE_NODE_DIR = "/opt/fibona/dist/node"


async def _upload_repl_source(environment) -> None:
    """Upload repl_agent source without host node_modules, tests, or local caches."""
    with TemporaryDirectory(prefix="repl-agent-src-") as staging:
        source = Path(staging) / "repl-agent"
        shutil.copytree(
            SOURCE,
            source,
            ignore=shutil.ignore_patterns(
                "node_modules", "tests", ".git", "*.zh.md", ".env", ".env.*", "__pycache__", "*.pyc"
            ),
        )
        await environment.upload_dir(str(source), "/installed-agent/repl-agent")


async def resolve_agent_owner(agent, environment) -> str:
    """Resolve the effective UID:GID used by exec_as_agent before chowning private directories."""
    identity = await agent.exec_as_agent(
        environment, command='printf "%s:%s\\n" "$(id -u)" "$(id -g)"', timeout_sec=15
    )
    owner = (identity.stdout or "").strip()
    parts = owner.split(":")
    if len(parts) != 2 or any(not part.isascii() or not part.isdecimal() for part in parts):
        raise ValueError("Could not resolve the effective agent UID:GID")
    return owner


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _node_arch(machine: str | None = None) -> str:
    raw = (machine or platform.machine()).lower()
    if raw in ("x86_64", "amd64", "x64"):
        return "x64"
    if raw in ("aarch64", "arm64"):
        return "arm64"
    raise RuntimeError(f"Unsupported architecture for the private Node bundle: {raw}")


def _ensure_node_tarball(cache_dir: Path, arch: str, log=print) -> Path:
    name = f"node-v{NODE_VERSION}-linux-{arch}.tar.gz"
    cached = cache_dir / name
    if cached.is_file() and _file_sha256(cached) == NODE_SHA256[arch]:
        return cached
    log(f"private Node: downloading {name}")
    with tempfile.NamedTemporaryFile(dir=cache_dir, prefix=".node-", suffix=".tar.gz", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            with urlopen(f"https://nodejs.org/dist/v{NODE_VERSION}/{name}", timeout=180) as response:
                shutil.copyfileobj(response, tmp)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    if (actual := _file_sha256(tmp_path)) != NODE_SHA256[arch]:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Private Node checksum mismatch for {name}: got {actual}")
    tmp_path.replace(cached)
    return cached


def _ensure_npm_cache(cache_dir: Path, node_tarball: Path, log=print) -> Path:
    """Build (once per package-lock) an npm cache archive that `npm ci --offline` can install from."""
    source = SOURCE / "node"
    lock_sha = _file_sha256(source / "package-lock.json")
    archive = cache_dir / f"repl-node-npm-cache-{lock_sha[:16]}.tar.gz"
    checksum = archive.with_suffix(".sha256")
    if archive.is_file() and checksum.is_file() and checksum.read_text().strip() == _file_sha256(archive):
        return archive
    log(f"private Node: populating offline npm cache ({lock_sha[:12]})")
    with tempfile.TemporaryDirectory(prefix="npm-cache-build-", dir=cache_dir) as directory:
        work = Path(directory)
        env = os.environ.copy()
        npm = shutil.which("npm")
        npm_cmd = [npm] if npm else None
        if platform.system() == "Linux":
            # Prefer the pinned tarball's npm over an old system Node.
            with tarfile.open(node_tarball, "r:*") as tar:
                tar.extractall(work / "node", filter="tar")
            (node_home,) = (work / "node").iterdir()
            env["PATH"] = f"{node_home / 'bin'}:{env.get('PATH', '')}"
            npm_cmd = [str(node_home / "bin/node"), str(node_home / "lib/node_modules/npm/bin/npm-cli.js")]
        if npm_cmd is None:
            raise RuntimeError("Preparing the offline npm cache requires npm on PATH (or a Linux host)")
        project = work / "project"
        project.mkdir()
        shutil.copy2(source / "package.json", project)
        shutil.copy2(source / "package-lock.json", project)
        subprocess.run([*npm_cmd, "ci", "--ignore-scripts", "--cache", str(work / "cache")], cwd=project, env=env, check=True)
        tmp_archive = work / archive.name
        with tarfile.open(tmp_archive, "w:gz") as tar:
            for entry in sorted((work / "cache").iterdir()):
                tar.add(entry, arcname=entry.name)
        tmp_archive.replace(archive)
        checksum.write_text(_file_sha256(archive) + "\n")
    return archive


def prepare_node_dist(eval_dir: Path, *, arch: str | None = None, log=print) -> dict:
    """Stage the pinned Linux Node.js tarball and offline npm cache under eval/dist/node for NodeReplAgent."""
    target_arch = _node_arch(arch)
    cache_dir = eval_dir / "cache" / "node"
    cache_dir.mkdir(parents=True, exist_ok=True)
    tarball = _ensure_node_tarball(cache_dir, target_arch, log=log)
    npm_cache = _ensure_npm_cache(cache_dir, tarball, log=log)
    dist = eval_dir / "dist" / "node"
    dist.mkdir(parents=True, exist_ok=True)
    os.chmod(dist, 0o755)
    for source, name in ((tarball, tarball.name), (npm_cache, NODE_NPM_CACHE)):
        shutil.copy2(source, dist / name)
        os.chmod(dist / name, 0o644)
    return {
        "version": NODE_VERSION,
        "arch": target_arch,
        "node_sha256": NODE_SHA256[target_arch],
        "npm_cache_sha256": _file_sha256(npm_cache),
    }


def install_node_command(npm_project: str) -> str:
    """Install pinned Node into NODE_DIR (offline tarball first) and `npm ci` the project (offline cache first)."""
    node_dir = shlex.quote(NODE_DIR)
    bin_dir = shlex.quote(f"{NODE_DIR}/bin")
    npm_bin = shlex.quote(f"{NODE_DIR}/bin/npm")
    npx_bin = shlex.quote(f"{NODE_DIR}/bin/npx")
    npm_cli = shlex.quote(f"{NODE_DIR}/lib/node_modules/npm/bin/npm-cli.js")
    npx_cli = shlex.quote(f"{NODE_DIR}/lib/node_modules/npm/bin/npx-cli.js")
    offline = shlex.quote(OFFLINE_NODE_DIR)
    npm_cache = shlex.quote(f"{OFFLINE_NODE_DIR}/{NODE_NPM_CACHE}")
    wrapper = "printf '#!/bin/sh\\nPATH=\"%s:$PATH\" exec \"%s\" \"%s\" \"$@\"\\n' " + f"{bin_dir} {shlex.quote(NODE_BIN)}"
    return (
        "set -euo pipefail; "
        'case "$(uname -m)" in '
        f'x86_64|amd64) arch=x64; sha={NODE_SHA256["x64"]} ;; '
        f'aarch64|arm64) arch=arm64; sha={NODE_SHA256["arm64"]} ;; '
        '*) echo "Unsupported architecture for private Node: $(uname -m)" >&2; exit 1 ;; '
        "esac; "
        f'tarball={offline}/"node-v{NODE_VERSION}-linux-$arch.tar.gz"; '
        'if [ ! -s "$tarball" ]; then '
        'tarball="$(mktemp)"; '
        f'curl -fsSL --retry 3 --retry-delay 2 "https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-linux-$arch.tar.gz" -o "$tarball"; '
        "fi; "
        'printf "%s  %s\\n" "$sha" "$tarball" | sha256sum -c - >/dev/null; '
        f'tar -xzf "$tarball" --strip-components=1 -C {node_dir}; '
        # Direct-Node wrappers work without node on PATH or with an older system node.
        f"rm -f {npm_bin} {npx_bin}; {wrapper} {npm_cli} > {npm_bin}; {wrapper} {npx_cli} > {npx_bin}; "
        f"chmod 755 {npm_bin} {npx_bin}; "
        f"cd {shlex.quote(npm_project)}; "
        f"if [ -s {npm_cache} ]; then "
        'cache="$(mktemp -d)"; '
        f'tar -xzf {npm_cache} -C "$cache"; '
        f'PATH={bin_dir}:"$PATH" {npm_bin} ci --ignore-scripts --offline --cache "$cache"; '
        'rm -rf "$cache"; '
        f'else PATH={bin_dir}:"$PATH" {npm_bin} ci --ignore-scripts; fi'
    )


class ReplAgentCleanupError(RuntimeError):
    """Fail the trial instead of allowing Harbor to verify an unquiesced agent environment."""


def batch_agent(source: str) -> str:
    """Keep cell 0 intact, replacing only the interactive entry with the eval entry."""
    if source.count(ENTRY) != 1 or not source.rstrip().endswith(ENTRY):
        raise ValueError("repl_agent agent entry changed; review the eval adapter")
    entry = 'await run_agent(Path("/installed-agent/repl-agent-task.txt").read_text(), interactive=False)\n'
    return source[: source.index(ENTRY)] + entry


def batch_node_agent(source: str) -> str:
    """Keep Node cell 0 intact, replacing only the interactive entry with the eval entry."""
    if source.count(NODE_ENTRY) != 1 or not source.rstrip().endswith(NODE_ENTRY):
        raise ValueError("repl_agent node agent entry changed; review the eval adapter")
    entry = (
        'await run_agent(require("node:fs").readFileSync("/installed-agent/repl-agent-task.txt", "utf8"), '
        "{ interactive: false });\n"
    )
    return source[: source.index(NODE_ENTRY)] + entry


def session_metrics(path: Path) -> dict:
    """Derive usage and logical-request latency from native records, without rewriting history."""
    totals = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
        "n_reasoning_tokens": 0,
        "cost_usd": 0.0,
    }
    missing = set()
    requests, outcomes = {}, set()
    errors, anomalies, latencies = 0, 0, []
    seen_usage = False
    complete = path.is_file()
    if complete:
        with path.open("rb") as source:
            index = 0
            for line in source:
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict):
                        raise ValueError("Expected a record object")
                except ValueError:
                    complete = False
                    continue
                if record.get("id") != index:
                    complete = False
                index += 1
                kind = record.get("type")
                if kind == "model_request":
                    requests[record["id"]] = record.get("time")
                elif kind in ("model_response", "model_request_error"):
                    request_id = record.get("request_id")
                    if request_id not in requests or request_id in outcomes:
                        complete = False
                        continue
                    outcomes.add(request_id)
                    try:
                        latency = (
                            datetime.fromisoformat(record["time"]) - datetime.fromisoformat(requests[request_id])
                        ).total_seconds()
                        latencies.append({"request_id": request_id, "seconds": latency, "status": record.get("status")})
                    except (KeyError, TypeError, ValueError):
                        complete = False
                    if kind == "model_request_error":
                        errors += 1
                        continue
                    usage = record.get("usage") if isinstance(record.get("usage"), dict) else None
                    if record.get("status") == "failed" or record.get("error"):
                        errors += 1
                    if not usage and (
                        record.get("status") != "completed" or record.get("accepted") is False or record.get("error")
                    ):
                        continue
                    usage = usage or {}
                    seen_usage = True
                    values = {
                        "n_input_tokens": usage.get("input_tokens"),
                        "n_cache_tokens": (usage.get("input_tokens_details") or {}).get("cached_tokens"),
                        "n_output_tokens": usage.get("output_tokens"),
                        "n_reasoning_tokens": (usage.get("output_tokens_details") or {}).get("reasoning_tokens"),
                        "cost_usd": usage.get("cost"),
                    }
                    for key, value in values.items():
                        if value is None:
                            missing.add(key)
                        else:
                            totals[key] += value
                    reasoning = values["n_reasoning_tokens"]
                    if (
                        reasoning is not None
                        and values["n_output_tokens"] is not None
                        and reasoning > values["n_output_tokens"]
                    ):
                        anomalies += 1
    pending = len(requests.keys() - outcomes)
    complete = complete and not pending
    return {
        "totals": {
            key: value if complete and seen_usage and key not in missing else None for key, value in totals.items()
        },
        "known_usage_subtotal": totals,
        "missing_usage_fields": sorted(missing),
        "request_log_complete": complete,
        "model_calls": len(requests),
        "model_errors": errors,
        "unfinished_requests": pending,
        "token_anomalies": anomalies,
        "request_latencies": latencies,
    }


class ReplAgent(BaseInstalledAgent):
    capabilities = AgentCapabilities(skills=True, mcp_servers=True)

    cell_language = "Python"

    def __init__(self, *args, base_url: str | None = None, **kwargs) -> None:
        self.base_url = base_url
        self.model_settings = ModelSettings.model_validate(
            {key: kwargs.pop(key) for key in ModelSettings.model_fields if key in kwargs}
        )
        super().__init__(*args, **kwargs)

    def task_instruction(self, instruction, environment) -> str:
        if (memory_mb := environment.task_env_config.memory_mb) is not None:
            instruction += (
                f"\n\nDeclared memory budget for this task's agent container: {memory_mb} MiB. "
                "Use this task budget even if system tools report more host memory."
            )
        if self.skills_dir:
            instruction += (
                f"\n\nTask skills are available in {self.skills_dir}. "
                "Read the SKILL.md files there and follow applicable instructions."
            )
        if self.mcp_servers:
            instruction += "\n\nConnect to the supplied MCP servers and call their tools from your " + self.cell_language + " cells:\n"
            instruction += json.dumps(
                [server.model_dump(mode="json", exclude_none=True) for server in self.mcp_servers]
            )
        return instruction

    @staticmethod
    def name() -> str:
        return "repl-agent"

    async def install(self, environment) -> None:
        await _upload_repl_source(environment)
        agent = self.logs_dir / "agent.py"
        agent.write_text(batch_agent((SOURCE / "python/agent.py").read_text()))
        await environment.upload_file(str(agent), "/installed-agent/repl-agent/python/agent.py")
        await environment.upload_file(str(PYTHON_PROCESS_RUNNER), REMOTE_PYTHON_RUNNER)
        owner = await resolve_agent_owner(self, environment)
        venv_q = shlex.quote(PYTHON_REPL_VENV)
        owned_dirs = " ".join(
            shlex.quote(path) for path in ("/installed-agent/repl-agent", REMOTE_PYTHON_RUNNER, PYTHON_REPL_VENV)
        )
        await self.exec_as_root(
            environment,
            command=(
                f"set -eu; rm -rf {venv_q}; mkdir -p {venv_q}; "
                f"chown -R {owner} {owned_dirs}; chmod -R u+rwX,go+rX {owned_dirs}"
            ),
        )
        await self.exec_as_agent(
            environment,
            command="set -eu; export UV_PYTHON_INSTALL_DIR=/opt/fibona/python; "
            f"/opt/fibona/dist/uv venv --python 3.12 --managed-python --offline {venv_q}; "
            f"{shlex.quote(f'{PYTHON_REPL_VENV}/bin/python')} -m ensurepip --default-pip; "
            "/opt/fibona/dist/uv pip install --offline --no-index --find-links /opt/fibona/dist "
            f"--python {shlex.quote(f'{PYTHON_REPL_VENV}/bin/python')} /opt/fibona/dist/fibona_agent-*.whl",
        )

    async def _run_with_cleanup_barrier(
        self,
        environment,
        *,
        runtime_cmd: str,
        runner_path: str,
        trial_command: str,
        env: dict[str, str],
    ) -> None:
        """Run the agent under a process-ownership token and verify all owned processes stop before verification."""
        token = uuid4().hex
        marker = f"/logs/agent/.repl-agent-stop-{token}"
        run_args = shlex.join([runner_path, "run", token, marker, trial_command])
        stop_args = shlex.join([runner_path, "stop", token, marker])
        try:
            await self.exec_as_agent(
                environment,
                command=f"FIBONA_PROCESS_OWNERS=:{token}: {runtime_cmd} {run_args}",
                env=env,
            )
        finally:
            cleanup = asyncio.create_task(
                asyncio.wait_for(
                    self.exec_as_agent(
                        environment,
                        command=f"{runtime_cmd} {stop_args}",
                        timeout_sec=15,
                    ),
                    timeout=20,
                )
            )
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    break
            try:
                cleanup.result()
            except (Exception, asyncio.CancelledError) as exc:
                raise ReplAgentCleanupError("REPL agent process cleanup did not confirm the agent stopped") from exc
            if cancelled:
                raise asyncio.CancelledError

    async def _prepare_run(self, instruction, environment) -> dict[str, str]:
        """Upload the task text and return the runtime environment for the agent process."""
        task = self.logs_dir / "instruction.txt"
        task.write_text(self.task_instruction(instruction, environment))
        await environment.upload_file(str(task), "/installed-agent/repl-agent-task.txt")
        await self.exec_as_root(environment, command="chmod 644 /installed-agent/repl-agent-task.txt")
        env = self.model_settings.environment(self.model_name or "gpt-6-astra", self.base_url)
        # The shared eval config uses FIBONA_*, while the standalone REPL uses OPENAI_*.
        for name in ("API_KEY", "BASE_URL"):
            if value := env.pop(f"FIBONA_{name}", None) or os.getenv(f"OPENAI_{name}"):
                env[f"OPENAI_{name}"] = value
        env["FIBONA_SESSION"] = "/logs/agent/session.jsonl"
        return env

    @with_prompt_template
    async def run(self, instruction, environment, context) -> None:
        env = await self._prepare_run(instruction, environment)
        python_bin = shlex.quote(f"{PYTHON_REPL_VENV}/bin/python")
        # Minimal task images may omit system CA certificates; fall back to certifi bundled in the venv.
        ca_fallback = (
            'if [ -z "${SSL_CERT_FILE:-}" ] && '
            "! (test -s /etc/ssl/certs/ca-certificates.crt || test -s /etc/ssl/cert.pem || "
            "test -s /etc/pki/tls/cert.pem || test -s /etc/pki/tls/certs/ca-bundle.crt || "
            "test -s /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem || test -s /etc/ssl/ca-bundle.pem); then "
            f'_ca="$({python_bin} -c \'import certifi; print(certifi.where())\' 2>/dev/null || true)"; '
            'if [ -n "$_ca" ] && [ -s "$_ca" ]; then '
            'export SSL_CERT_FILE="$_ca"; '
            '[ -n "${REQUESTS_CA_BUNDLE:-}" ] || export REQUESTS_CA_BUNDLE="$_ca"; '
            "fi; unset _ca; fi; "
        )
        trial_command = (
            f"{ca_fallback}"
            f"{python_bin} /installed-agent/repl-agent/python/main.py "
            "< /dev/null > /logs/agent/console.txt 2>&1; "
            'status=$?; tail -c 65536 /logs/agent/console.txt; exit "$status"'
        )
        await self._run_with_cleanup_barrier(
            environment,
            runtime_cmd=python_bin,
            runner_path=REMOTE_PYTHON_RUNNER,
            trial_command=trial_command,
            env=env,
        )

    def populate_context_post_run(self, context) -> None:
        metrics = session_metrics(self.logs_dir / "session.jsonl")
        for key in ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"):
            setattr(context, key, metrics["totals"][key])
        context.metadata = {key: value for key, value in metrics.items() if key != "request_latencies"}
        (self.logs_dir / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")
        try:
            trajectory = convert(self.logs_dir, self.model_name)
            if trajectory is not None:
                totals = metrics["totals"]
                trajectory.final_metrics = FinalMetrics(
                    total_prompt_tokens=totals["n_input_tokens"],
                    total_completion_tokens=totals["n_output_tokens"],
                    total_cached_tokens=totals["n_cache_tokens"],
                    total_cost_usd=totals["cost_usd"],
                    total_steps=len(trajectory.steps),
                    extra={"reasoning_tokens": totals["n_reasoning_tokens"]}
                    if totals["n_reasoning_tokens"] is not None
                    else None,
                )
                (self.logs_dir / "trajectory.json").write_text(format_trajectory_json(trajectory.to_json_dict()))
        except Exception:
            self.logger.warning("Could not convert REPL session to a trajectory", exc_info=True)


class NodeReplAgent(ReplAgent):
    """Run the checkout's experimental Node.js REPL agent through the standard eval job lifecycle."""

    cell_language = "Node.js"

    @staticmethod
    def name() -> str:
        return "repl-node-agent"

    async def install(self, environment) -> None:
        await _upload_repl_source(environment)
        agent = self.logs_dir / "agent.js"
        agent.write_text(batch_node_agent((SOURCE / "node/agent.js").read_text()))
        await environment.upload_file(str(agent), "/installed-agent/repl-agent/node/agent.js")
        await environment.upload_file(str(NODE_PROCESS_RUNNER), REMOTE_NODE_RUNNER)
        owner = await resolve_agent_owner(self, environment)
        env_dir_q = shlex.quote(NODE_REPL_ENV)
        node_q = shlex.quote(NODE_DIR)
        owned_dirs = " ".join(
            shlex.quote(path) for path in ("/installed-agent/repl-agent", REMOTE_NODE_RUNNER, NODE_REPL_ENV, NODE_DIR)
        )
        await self.exec_as_root(
            environment,
            command=(
                f"set -eu; rm -rf {env_dir_q} {node_q}; mkdir -p {env_dir_q} {node_q}; "
                f"chown -R {owner} {owned_dirs}; chmod -R u+rwX,go+rX {owned_dirs}"
            ),
        )
        offline = shlex.quote(OFFLINE_NODE_DIR)
        offline_probe = await environment.exec(
            command=(
                'case "$(uname -m)" in x86_64|amd64) arch=x64 ;; aarch64|arm64) arch=arm64 ;; *) exit 1 ;; esac; '
                f'test -s {offline}/"node-v{NODE_VERSION}-linux-$arch.tar.gz" && test -s {offline}/{NODE_NPM_CACHE}'
            ),
            user="root",
        )
        if offline_probe.return_code != 0:
            ca_bundle = await environment.exec(
                command=(
                    "test -s /etc/ssl/certs/ca-certificates.crt || "
                    "test -s /etc/ssl/cert.pem || test -s /etc/pki/tls/certs/ca-bundle.crt"
                ),
                user="root",
            )
            dependencies = ("curl",) if ca_bundle.return_code == 0 else ("curl", "ca_certificates")
            await self.ensure_system_dependencies(environment, dependencies)
        await self.exec_as_agent(environment, command=install_node_command("/installed-agent/repl-agent/node"))

    @with_prompt_template
    async def run(self, instruction, environment, context) -> None:
        env = await self._prepare_run(instruction, environment)
        env["FIBONA_REPL_ENV"] = NODE_REPL_ENV
        env["NODE_USE_ENV_PROXY"] = "1"
        trial_command = (
            f"{shlex.quote(NODE_BIN)} /installed-agent/repl-agent/node/main.js "
            "< /dev/null > /logs/agent/console.txt 2>&1; "
            'status=$?; tail -c 65536 /logs/agent/console.txt; exit "$status"'
        )
        await self._run_with_cleanup_barrier(
            environment,
            runtime_cmd=shlex.quote(NODE_BIN),
            runner_path=REMOTE_NODE_RUNNER,
            trial_command=trial_command,
            env=env,
        )
