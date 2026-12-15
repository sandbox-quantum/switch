import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { expect, it, vi } from 'vitest';
import { fenceDeadOwner, killProcessTree } from './process-fence';

function terminateGroup(pid: number): void {
  try {
    process.kill(-pid, 'SIGKILL');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ESRCH') throw error;
  }
}

it.skipIf(process.platform === 'win32')(
  'fences provider children after a real host process crash',
  async () => {
    const owner = spawn(
      process.execPath,
      [
        '-e',
        `
    const { spawn } = require('node:child_process');
    const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });
    console.log(child.pid);
    setInterval(() => {}, 1000);
  `,
      ],
      { detached: true, stdio: ['ignore', 'pipe', 'ignore'] }
    );
    const pid = owner.pid!;
    let fenced = false;
    try {
      await once(owner.stdout!, 'data');
      await expect(fenceDeadOwner(pid, pid, null)).rejects.toThrow('still alive');
      const exited = once(owner, 'exit');
      owner.kill('SIGKILL');
      await exited;
      await fenceDeadOwner(pid, pid, null);
      fenced = true;
      expect(() => process.kill(-pid, 0)).toThrow();
    } finally {
      if (!fenced) terminateGroup(pid);
    }
  }
);

it.skipIf(process.platform === 'win32')(
  'accepts a group exiting between the liveness check and fencing',
  async () => {
    const gone = Object.assign(new Error('Process exited'), { code: 'ESRCH' });
    const kill = vi
      .spyOn(process, 'kill')
      .mockImplementationOnce(() => {
        throw gone;
      })
      .mockReturnValueOnce(true)
      .mockImplementationOnce(() => {
        throw gone;
      });
    try {
      await expect(fenceDeadOwner(12345, 12345, null)).resolves.toBeUndefined();
      expect(kill).toHaveBeenLastCalledWith(-12345, 'SIGKILL');
    } finally {
      kill.mockRestore();
    }
  }
);

it.skipIf(process.platform === 'win32')(
  'waits for confirmed exit after a transient permission error during group teardown',
  async () => {
    const gone = Object.assign(new Error('Process exited'), { code: 'ESRCH' });
    const denied = Object.assign(new Error('Permission denied'), { code: 'EPERM' });
    const kill = vi
      .spyOn(process, 'kill')
      .mockImplementationOnce(() => {
        throw gone;
      })
      .mockReturnValueOnce(true)
      .mockReturnValueOnce(true)
      .mockImplementationOnce(() => {
        throw denied;
      })
      .mockImplementationOnce(() => {
        throw gone;
      });
    try {
      await expect(fenceDeadOwner(12345, 12345, null)).resolves.toBeUndefined();
      expect(kill).toHaveBeenCalledTimes(5);
    } finally {
      kill.mockRestore();
    }
  }
);

const throws = (code: string) => () => {
  throw Object.assign(new Error(code), { code });
};

// macOS answers EPERM for a group left with only unreaped members, as it can
// be the moment a host exits.
it.skipIf(process.platform === 'win32').each([
  ['checking it', [throws('EPERM'), throws('EPERM')]],
  ['killing it', [(): true => true, throws('EPERM')]],
])('waits out a group that answers EPERM when %s', async (_when, answers) => {
  const kill = vi.spyOn(process, 'kill');
  for (const answer of [throws('ESRCH'), ...answers, throws('ESRCH')])
    kill.mockImplementationOnce(answer);
  try {
    await expect(fenceDeadOwner(12345, 12345, null)).resolves.toBeUndefined();
    expect(kill).toHaveBeenLastCalledWith(-12345, 0);
  } finally {
    kill.mockRestore();
  }
});

it.skipIf(process.platform === 'win32')(
  'does not assume a group is gone when permission stays denied',
  async () => {
    const gone = Object.assign(new Error('Process exited'), { code: 'ESRCH' });
    const denied = Object.assign(new Error('Permission denied'), { code: 'EPERM' });
    const kill = vi
      .spyOn(process, 'kill')
      .mockImplementationOnce(() => {
        throw gone;
      })
      .mockReturnValueOnce(true)
      .mockReturnValueOnce(true)
      .mockImplementation(() => {
        throw denied;
      });
    try {
      const result = expect(fenceDeadOwner(12345, 12345, null)).rejects.toThrow('has not exited');
      await result;
    } finally {
      kill.mockRestore();
    }
  },
  10000
);

it.each([1, 0, -1, Number.NaN])(
  'rejects invalid owner PID %s without signaling any process',
  async (pid) => {
    const kill = vi.spyOn(process, 'kill');
    try {
      await expect(fenceDeadOwner(pid, pid, null)).rejects.toThrow(
        'Invalid shared host owner PID.'
      );
      await expect(killProcessTree(pid)).rejects.toThrow('Invalid process to kill.');
      expect(kill).not.toHaveBeenCalled();
    } finally {
      kill.mockRestore();
    }
  }
);

it.skipIf(process.platform === 'win32')(
  'kills a process tree across detached process groups',
  async () => {
    const parent = spawn(
      process.execPath,
      [
        '-e',
        `
    const { spawn } = require('node:child_process');
    const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { detached: true, stdio: 'ignore' });
    console.log(child.pid);
    setInterval(() => {}, 1000);
  `,
      ],
      { detached: true, stdio: ['ignore', 'pipe', 'ignore'] }
    );
    const parentPid = parent.pid!;
    let childPid = 0;
    try {
      const [line] = await once(parent.stdout!, 'data');
      childPid = Number(String(line).trim());
      const exited = once(parent, 'exit');
      await killProcessTree(parentPid);
      await exited;
      expect(() => process.kill(parentPid, 0)).toThrow(expect.objectContaining({ code: 'ESRCH' }));
      await vi.waitFor(() => {
        expect(() => process.kill(childPid, 0)).toThrow(expect.objectContaining({ code: 'ESRCH' }));
      });
    } finally {
      terminateGroup(parentPid);
      if (childPid > 1) terminateGroup(childPid);
    }
  }
);
