import type * as childProcessModule from 'node:child_process';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { describe, expect, it, vi } from 'vitest';
import { fenceDeadOwner, killProcessTree, processCommandLine } from './process-fence';
import {
  descendants,
  listWindowsProcesses,
  windowsProcess,
  type WindowsProcess,
} from './windows-processes';

let mockExecFile: ((file: string, args: string[], options: any, callback: any) => void) | null =
  null;

vi.mock('node:child_process', async (importOriginal) => {
  const actual = await importOriginal<typeof childProcessModule>();
  return {
    ...actual,
    execFile: (file: string, ...rest: any[]) => {
      if (mockExecFile) {
        const callback =
          typeof rest[rest.length - 1] === 'function' ? rest[rest.length - 1] : undefined;
        const options = rest.length > 1 && typeof rest[1] === 'object' ? rest[1] : {};
        const args = Array.isArray(rest[0]) ? rest[0] : [];
        return mockExecFile(file, args, options, callback);
      }
      return (actual.execFile as any)(file, ...rest);
    },
  };
});

const at = (seconds: number) => Date.UTC(2026, 0, 1) + seconds * 1000;
const proc = (pid: number, ppid: number, created: number): WindowsProcess => ({
  pid,
  ppid,
  createdAt: at(created),
  commandLine: null,
});

describe('descendants', () => {
  it('walks children and grandchildren of a live root', () => {
    const processes = [proc(10, 1, 0), proc(11, 10, 5), proc(12, 11, 6), proc(20, 1, 3)];
    expect(descendants(processes, 10, null).map((entry) => entry.pid)).toEqual([11, 12]);
  });

  it('finds orphans that still name a root that has exited', () => {
    const processes = [proc(11, 10, 5), proc(12, 11, 6)];
    expect(descendants(processes, 10, at(0)).map((entry) => entry.pid)).toEqual([11, 12]);
  });

  it('skips a process created before its supposed parent: its parent id was reused', () => {
    const processes = [proc(10, 1, 100), proc(11, 10, 5)];
    expect(descendants(processes, 10, null)).toEqual([]);
  });

  it('leaves alone what a newer process holding the id started', () => {
    // The owner started at 0 and died; pid 10 now belongs to a process from 50.
    const processes = [proc(10, 1, 50), proc(11, 10, 5), proc(12, 10, 60)];
    expect(descendants(processes, 10, at(0)).map((entry) => entry.pid)).toEqual([11]);
  });

  it('survives a parent cycle', () => {
    const processes = [proc(11, 12, 5), proc(12, 11, 6)];
    expect(descendants(processes, 11, at(0)).map((entry) => entry.pid)).toEqual([12]);
  });
});

describe('listWindowsProcesses', () => {
  it('constructs a command without filter when omitted', async () => {
    let capturedArgs: string[] = [];
    mockExecFile = (_file, args, _options, callback) => {
      capturedArgs = args;
      callback?.(null, { stdout: '[]', stderr: '' });
    };
    try {
      const result = await listWindowsProcesses();
      expect(result).toEqual([]);
      const commandArg = capturedArgs[capturedArgs.indexOf('-Command') + 1];
      expect(commandArg).toContain('Get-CimInstance Win32_Process |');
      expect(commandArg).not.toContain('$filter =');
    } finally {
      mockExecFile = null;
    }
  });

  it('safely encodes filter to prevent command injection', async () => {
    let capturedArgs: string[] = [];
    mockExecFile = (_file, args, _options, callback) => {
      capturedArgs = args;
      callback?.(null, { stdout: '[]', stderr: '' });
    };
    try {
      const maliciousFilter = "Name = 'node.exe'; Start-Process calc.exe; #";
      const result = await listWindowsProcesses(maliciousFilter);
      expect(result).toEqual([]);
      const commandArg = capturedArgs[capturedArgs.indexOf('-Command') + 1];
      expect(commandArg).toContain('Get-CimInstance Win32_Process -Filter $filter');
      expect(commandArg).not.toContain('Start-Process calc.exe');
      const expectedBase64 = Buffer.from(maliciousFilter, 'utf8').toString('base64');
      expect(commandArg).toContain(expectedBase64);
    } finally {
      mockExecFile = null;
    }
  });

  it('rejects filters containing null bytes', async () => {
    await expect(listWindowsProcesses('Name = \0test')).rejects.toThrow('null bytes');
  });

  it('queries a single process by id via windowsProcess', async () => {
    let capturedArgs: string[] = [];
    mockExecFile = (_file, args, _options, callback) => {
      capturedArgs = args;
      callback?.(null, {
        stdout: JSON.stringify([
          { p: 1234, pp: 5678, c: '2026-01-01T00:00:00.000Z', l: 'node.exe' },
        ]),
        stderr: '',
      });
    };
    try {
      const proc = await windowsProcess(1234);
      expect(proc).toEqual({
        pid: 1234,
        ppid: 5678,
        createdAt: Date.parse('2026-01-01T00:00:00.000Z'),
        commandLine: 'node.exe',
      });
      const commandArg = capturedArgs[capturedArgs.indexOf('-Command') + 1];
      expect(commandArg).toContain('Get-CimInstance Win32_Process -Filter $filter');
      expect(commandArg).toContain(Buffer.from('ProcessId = 1234', 'utf8').toString('base64'));
    } finally {
      mockExecFile = null;
    }
  });
});

/** A process that starts a child which outlives it, printing the child's pid. */
const PARENT_OF_A_SURVIVOR = `
  const { spawn } = require('node:child_process');
  const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore', detached: true, windowsHide: true });
  console.log(child.pid);
  setInterval(() => {}, 1000);
`;

function exists(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

describe.runIf(process.platform === 'win32')('on Windows', () => {
  it('lists this process with its command line', async () => {
    const processes = await listWindowsProcesses();
    const self = processes.find((entry) => entry.pid === process.pid);
    expect(self?.ppid).toBe(process.ppid);
    expect(await processCommandLine(process.pid)).toContain('node');
  }, 60_000);

  it('answers null for a process that is gone', async () => {
    const child = spawn(process.execPath, ['-e', ''], { windowsHide: true });
    await once(child, 'exit');
    expect(await processCommandLine(child.pid!)).toBeNull();
  }, 60_000);

  it('fences what a crashed owner left running', async () => {
    const startedAt = Date.now();
    const owner = spawn(process.execPath, ['-e', PARENT_OF_A_SURVIVOR], {
      stdio: ['ignore', 'pipe', 'ignore'],
      windowsHide: true,
    });
    const [line] = await once(owner.stdout!, 'data');
    const survivor = Number(String(line).trim());
    try {
      await expect(fenceDeadOwner(owner.pid!, null, startedAt)).rejects.toThrow('still alive');
      const exited = once(owner, 'exit');
      owner.kill();
      await exited;
      expect(exists(survivor)).toBe(true);
      await fenceDeadOwner(owner.pid!, null, startedAt);
      expect(exists(survivor)).toBe(false);
    } finally {
      if (exists(survivor)) process.kill(survivor);
    }
  }, 120_000);

  it('kills a whole tree', async () => {
    const owner = spawn(process.execPath, ['-e', PARENT_OF_A_SURVIVOR], {
      stdio: ['ignore', 'pipe', 'ignore'],
      windowsHide: true,
    });
    const [line] = await once(owner.stdout!, 'data');
    const survivor = Number(String(line).trim());
    try {
      const exited = once(owner, 'exit');
      await killProcessTree(owner.pid!);
      await exited;
      expect(exists(survivor)).toBe(false);
    } finally {
      if (exists(survivor)) process.kill(survivor);
    }
  }, 120_000);
});
