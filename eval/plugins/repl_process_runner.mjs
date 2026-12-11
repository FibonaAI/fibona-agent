// Process ownership runner and /proc cleanup barrier for NodeReplAgent trials.
import { execFile, spawn } from 'node:child_process';
import { existsSync, writeFileSync } from 'node:fs';
import { readdir, readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);
const OWNERSHIP_KEY = 'FIBONA_PROCESS_OWNERS';

function parseLinuxProcStat(stat) {
  const close = stat.lastIndexOf(')');
  if (close === -1) return null;
  const pid = Number(stat.slice(0, stat.indexOf('(')).trim());
  const fields = stat.slice(close + 2).trim().split(/\s+/);
  const state = fields[0] ?? '';
  const ppid = Number(fields[1]);
  const pgid = Number(fields[2]);
  if (!Number.isInteger(pid) || !Number.isInteger(ppid) || !Number.isInteger(pgid)) return null;
  return { pid, ppid, pgid, state };
}

async function readLinuxProcessCensus(procRoot = '/proc') {
  const entries = (await readdir(procRoot)).filter(name => /^\d+$/.test(name));
  const rows = [];
  for (let offset = 0; offset < entries.length; offset += 32) {
    const batch = await Promise.all(entries.slice(offset, offset + 32).map(async name => {
      try {
        return parseLinuxProcStat(await readFile(`${procRoot}/${name}/stat`, 'utf8'));
      } catch (error) {
        if (['ENOENT', 'ESRCH', 'EACCES', 'EPERM'].includes(error.code)) return null;
        throw error;
      }
    }));
    rows.push(...batch.filter(Boolean));
  }
  return rows;
}

export async function listOwnedProcesses(token, { rootPids = [], procRoot = '/proc' } = {}) {
  const censusOptions = { maxBuffer: 32 * 1024 * 1024, timeout: 2000, env: { ...process.env, [OWNERSHIP_KEY]: '' } };
  let rows;
  if (process.platform === 'linux') {
    rows = await readLinuxProcessCensus(procRoot);
  } else if (process.platform === 'darwin') {
    const census = execFileAsync('ps', ['-axo', 'pid=,ppid=,pgid=,stat='], censusOptions);
    const censusPid = census.child.pid;
    const { stdout } = await census;
    rows = stdout.trim().split('\n').map(line => {
      const [pid, ppid, pgid, state] = line.trim().split(/\s+/);
      return { pid: Number(pid), ppid: Number(ppid), pgid: Number(pgid), state };
    }).filter(row => row.pid !== censusPid);
  } else {
    throw new Error('REPL process ownership requires Linux or macOS');
  }
  rows = rows.filter(row => row.pid && !row.state.includes('Z') && row.pid !== process.pid);
  const owned = new Set(rootPids.filter(pid => Number.isInteger(pid) && pid > 0));
  const marker = `:${token}:`;
  if (process.platform === 'linux') {
    for (let offset = 0; offset < rows.length; offset += 32) {
      await Promise.all(rows.slice(offset, offset + 32).map(async row => {
        try {
          const env = await readFile(`${procRoot}/${row.pid}/environ`, 'utf8');
          if (env.split('\0').some(value => value.startsWith(OWNERSHIP_KEY + '=') && value.includes(marker))) owned.add(row.pid);
        } catch (error) {
          if (!['ENOENT', 'ESRCH', 'EACCES', 'EPERM'].includes(error.code)) throw error;
        }
      }));
    }
  } else if (process.platform === 'darwin') {
    const { stdout: commands } = await execFileAsync('ps', ['-ww', '-axo', 'pid=,command='], censusOptions);
    const commandByPid = new Map(commands.split('\n').map(line => {
      const match = line.trimStart().match(/^(\d+)\s+(.*)$/);
      return match ? [Number(match[1]), match[2]] : [0, ''];
    }));
    const { stdout: environments } = await execFileAsync('ps', ['eww', '-axo', 'pid=,command='], censusOptions);
    for (const line of environments.split('\n')) {
      const match = line.trimStart().match(/^(\d+)\s+(.*)$/);
      if (!match) continue;
      const pid = Number(match[1]);
      const command = commandByPid.get(pid);
      if (!command || !match[2].startsWith(command + ' ')) continue;
      const fields = match[2].slice(command.length + 1).split(' ');
      if (fields.some(field => field.startsWith(OWNERSHIP_KEY + '=') && field.slice(OWNERSHIP_KEY.length + 1).includes(marker))) owned.add(pid);
    }
  }
  let changed;
  do {
    changed = false;
    for (const row of rows) if (owned.has(row.ppid) && !owned.has(row.pid)) { owned.add(row.pid); changed = true; }
  } while (changed);
  return rows.filter(row => owned.has(row.pid));
}

export async function stopOwnedProcesses(token, { graceMs = 300, timeoutMs = 5000, rootPids = [] } = {}) {
  const signal = (pid, name) => {
    try { process.kill(pid, name); } catch (error) { if (error.code !== 'ESRCH') throw error; }
  };
  const signalOwned = (rows, name) => {
    for (const row of rows) if (row.pid === row.pgid) signal(-row.pgid, name);
    for (const row of rows) signal(row.pid, name);
  };
  const initial = await listOwnedProcesses(token, { rootPids });
  const observedRoots = [...new Set([...rootPids, ...initial.map(row => row.pid)])];
  signalOwned(initial, 'SIGTERM');
  if (initial.length) await delay(graceMs);
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const remaining = await listOwnedProcesses(token, { rootPids: observedRoots });
    if (!remaining.length) return;
    signalOwned(remaining, 'SIGSTOP');
    const frozen = await listOwnedProcesses(token, { rootPids: [...observedRoots, ...remaining.map(row => row.pid)] });
    signalOwned(frozen, 'SIGKILL');
    if (Date.now() >= deadline) throw new Error('REPL process cleanup could not confirm owned processes stopped');
    await delay(25);
  }
}

export async function runRemoteCommand(mode, token, marker, command) {
  if (!/^[a-f0-9]{32}$/.test(token)) throw new Error('REPL remote ownership token is invalid');
  if (mode === 'stop') {
    writeFileSync(marker, token, { flag: 'a' });
    await stopOwnedProcesses(token);
    return 0;
  }
  if (mode !== 'run') throw new Error('REPL remote runner mode is invalid');
  if (existsSync(marker)) return 1;
  const existing = process.env[OWNERSHIP_KEY];
  const env = { ...process.env, [OWNERSHIP_KEY]: existing ? `${existing}:${token}:` : `:${token}:` };
  const child = spawn('bash', ['-c', command], { env, stdio: 'inherit', detached: true });
  let cleanup;
  let forceTimer;
  const signalGroup = name => {
    try { process.kill(-child.pid, name); } catch (error) { if (error.code !== 'ESRCH') throw error; }
  };
  const terminate = () => {
    signalGroup('SIGTERM');
    forceTimer ??= setTimeout(() => signalGroup('SIGKILL'), 2000);
    cleanup ??= stopOwnedProcesses(token, { rootPids: [child.pid] });
    cleanup.catch(() => {});
  };
  process.on('SIGTERM', terminate);
  process.on('SIGINT', terminate);
  try {
    const code = await new Promise((accept, reject) => {
      child.once('error', reject);
      child.once('exit', accept);
    });
    return code ?? 1;
  } finally {
    clearTimeout(forceTimer);
    try {
      await cleanup;
      await stopOwnedProcesses(token, { rootPids: [child.pid] });
    } finally {
      process.removeListener('SIGTERM', terminate);
      process.removeListener('SIGINT', terminate);
    }
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  runRemoteCommand(...process.argv.slice(2)).then(
    code => process.exit(code),
    error => { console.error(error); process.exit(1); },
  );
}
