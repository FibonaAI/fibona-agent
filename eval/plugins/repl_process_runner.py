"""Process ownership runner and /proc cleanup barrier for ReplAgent trials."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

OWNERSHIP_KEY = "FIBONA_PROCESS_OWNERS"
TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")


def _parse_linux_stat(stat_text: str) -> tuple[int, str, int, int] | None:
    close = stat_text.rfind(")")
    if close == -1:
        return None
    try:
        pid = int(stat_text[: stat_text.index("(")].strip())
        fields = stat_text[close + 2 :].split()
        return pid, fields[0], int(fields[1]), int(fields[2])
    except (ValueError, IndexError):
        return None


def _read_linux_census(proc_root: str = "/proc") -> list[dict[str, int | str]]:
    rows: list[dict[str, int | str]] = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return rows
    for name in entries:
        if not name.isdigit():
            continue
        try:
            stat_text = Path(proc_root, name, "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        parsed = _parse_linux_stat(stat_text)
        if parsed is None:
            continue
        pid, state, ppid, pgid = parsed
        rows.append({"pid": pid, "ppid": ppid, "pgid": pgid, "state": state})
    return rows


def _read_darwin_census(marker: str) -> tuple[list[dict[str, int | str]], set[int]]:
    env = {**os.environ, OWNERSHIP_KEY: ""}
    base = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,stat="], capture_output=True, text=True, env=env, timeout=2)
    rows: list[dict[str, int | str]] = []
    for line in base.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) < 4:
            continue
        try:
            rows.append({"pid": int(parts[0]), "ppid": int(parts[1]), "pgid": int(parts[2]), "state": parts[3]})
        except ValueError:
            continue
    cmds = subprocess.run(["ps", "-ww", "-axo", "pid=,command="], capture_output=True, text=True, env=env, timeout=2)
    cmd_by_pid: dict[int, str] = {}
    for line in cmds.stdout.splitlines():
        match = re.match(r"^\s*(\d+)\s+(.*)$", line)
        if match:
            cmd_by_pid[int(match.group(1))] = match.group(2)
    envs = subprocess.run(["ps", "eww", "-axo", "pid=,command="], capture_output=True, text=True, env=env, timeout=2)
    owned: set[int] = set()
    prefix = OWNERSHIP_KEY + "="
    for line in envs.stdout.splitlines():
        match = re.match(r"^\s*(\d+)\s+(.*)$", line)
        if not match:
            continue
        pid = int(match.group(1))
        cmd = cmd_by_pid.get(pid)
        if not cmd or not match.group(2).startswith(cmd + " "):
            continue
        for field in match.group(2)[len(cmd) + 1 :].split(" "):
            if field.startswith(prefix) and marker in field[len(prefix) :]:
                owned.add(pid)
                break
    return rows, owned


def list_owned_processes(token: str, *, root_pids: list[int] | None = None, proc_root: str = "/proc") -> list[dict[str, int | str]]:
    marker = f":{token}:"
    owned: set[int] = {pid for pid in (root_pids or []) if isinstance(pid, int) and pid > 0}
    if sys.platform.startswith("linux"):
        rows = _read_linux_census(proc_root)
        prefix = OWNERSHIP_KEY + "="
        for row in rows:
            pid = int(row["pid"])
            if pid == os.getpid() or "Z" in str(row["state"]):
                continue
            try:
                raw = Path(proc_root, str(pid), "environ").read_bytes().decode("utf-8", errors="replace")
            except OSError:
                continue
            if any(entry.startswith(prefix) and marker in entry[len(prefix) :] for entry in raw.split("\0")):
                owned.add(pid)
    elif sys.platform == "darwin":
        rows, env_owned = _read_darwin_census(marker)
        owned.update(env_owned)
    else:
        raise RuntimeError("REPL process ownership requires Linux or macOS")

    rows = [row for row in rows if int(row["pid"]) != os.getpid() and "Z" not in str(row["state"])]
    changed = True
    while changed:
        changed = False
        for row in rows:
            pid, ppid = int(row["pid"]), int(row["ppid"])
            if ppid in owned and pid not in owned:
                owned.add(pid)
                changed = True
    return [row for row in rows if int(row["pid"]) in owned]


def _signal_pid(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def _signal_owned(rows: list[dict[str, int | str]], sig: int) -> None:
    for row in rows:
        if int(row["pid"]) == int(row["pgid"]):
            _signal_pid(-int(row["pgid"]), sig)
    for row in rows:
        _signal_pid(int(row["pid"]), sig)


def stop_owned_processes(token: str, *, grace_s: float = 0.3, timeout_s: float = 5.0, root_pids: list[int] | None = None) -> None:
    initial = list_owned_processes(token, root_pids=root_pids)
    observed = list({*(root_pids or []), *(int(row["pid"]) for row in initial)})
    _signal_owned(initial, signal.SIGTERM)
    if initial:
        time.sleep(grace_s)
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = list_owned_processes(token, root_pids=observed)
        if not remaining:
            return
        _signal_owned(remaining, signal.SIGSTOP)
        frozen = list_owned_processes(token, root_pids=list({*observed, *(int(row["pid"]) for row in remaining)}))
        _signal_owned(frozen, signal.SIGKILL)
        if time.monotonic() >= deadline:
            raise RuntimeError("REPL process cleanup could not confirm owned processes stopped")
        time.sleep(0.025)


def run_remote_command(mode: str, token: str, marker: str, command: str = "") -> int:
    if not TOKEN_RE.match(token):
        raise ValueError("REPL remote ownership token is invalid")
    if mode == "stop":
        with open(marker, "a", encoding="utf-8") as stream:
            stream.write(token)
        stop_owned_processes(token)
        return 0
    if mode != "run":
        raise ValueError("REPL remote runner mode is invalid")
    if os.path.exists(marker):
        return 1
    existing = os.environ.get(OWNERSHIP_KEY, "")
    env = {**os.environ, OWNERSHIP_KEY: f"{existing}:{token}:" if existing else f":{token}:"}
    child = subprocess.Popen(["bash", "-c", command], env=env, start_new_session=True)

    def _terminate(_signum, _frame):
        _signal_pid(-child.pid, signal.SIGTERM)

    prev_term = signal.signal(signal.SIGTERM, _terminate)
    prev_int = signal.signal(signal.SIGINT, _terminate)
    try:
        return child.wait()
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        stop_owned_processes(token, root_pids=[child.pid])


if __name__ == "__main__":
    if len(sys.argv) < 4:
        sys.exit("usage: repl_process_runner.py <run|stop> <token> <marker> [command]")
    sys.exit(run_remote_command(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else ""))
