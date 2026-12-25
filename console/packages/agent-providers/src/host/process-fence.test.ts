import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm, utimes, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import { ownerJudge } from './owner-judge';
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

describe.skipIf(process.platform === 'win32')(
  'the judged fence a Linux host uses outside a box',
  () => {
    async function lockFor(pid: number, written?: Date): Promise<{ dir: string; lock: string }> {
      const dir = await mkdtemp(join(tmpdir(), 'judged-fence-'));
      const lock = join(dir, 'shared-owner.lock');
      await writeFile(lock, JSON.stringify({ pid, group: pid, token: 't' }));
      if (written) await utimes(lock, written, written);
      return { dir, lock };
    }

    it('is not used on macOS or Windows, which keep the plain fence', async () => {
      await expect(ownerJudge('darwin')).resolves.toBeNull();
      await expect(ownerJudge('win32')).resolves.toBeNull();
    });

    it('fences nothing for a lock whose id another process holds now: that process and its group live on', async () => {
      // After a restart the lock's id is the parent's (or anyone's): the plain
      // fence would refuse for ever, or kill the group of whoever has it now.
      const judge = (await ownerJudge('linux'))!;
      const kill = vi.spyOn(process, 'kill');
      const { dir, lock } = await lockFor(
        process.ppid,
        new Date(Date.now() - 4 * 24 * 3600 * 1000)
      );
      const info = vi.spyOn(console, 'info').mockImplementation(() => {});
      try {
        await expect(fenceDeadOwner(process.ppid, process.ppid, null)).rejects.toThrow(
          'still alive'
        );
        kill.mockClear();
        await expect(
          judge.fenceDeadOwner(process.ppid, process.ppid, null, lock)
        ).resolves.toBeUndefined();
        expect(kill.mock.calls.filter(([, signal]) => signal === 'SIGKILL')).toEqual([]);
        expect(() => process.kill(process.ppid, 0)).not.toThrow();
      } finally {
        kill.mockRestore();
        info.mockRestore();
        await rm(dir, { recursive: true, force: true });
      }
    });

    it('still refuses for a current lock whose owner is alive', async () => {
      const judge = (await ownerJudge('linux'))!;
      const { dir, lock } = await lockFor(process.ppid);
      try {
        await expect(judge.fenceDeadOwner(process.ppid, process.ppid, null, lock)).rejects.toThrow(
          'FENCING_REQUIRED: the shared host owner is still alive.'
        );
      } finally {
        await rm(dir, { recursive: true, force: true });
      }
    });

    it('still fences the group of an owner that died in this machine’s life', async () => {
      const owner = spawn(
        process.execPath,
        [
          '-e',
          `const child = require('node:child_process').spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });
         console.log(child.pid);
         setInterval(() => {}, 1000);`,
        ],
        { detached: true, stdio: ['ignore', 'pipe', 'ignore'] }
      );
      const pid = owner.pid!;
      const { dir, lock } = await lockFor(pid);
      let fenced = false;
      try {
        await once(owner.stdout!, 'data');
        const judge = (await ownerJudge('linux'))!;
        const exited = once(owner, 'exit');
        owner.kill('SIGKILL');
        await exited;
        await judge.fenceDeadOwner(pid, pid, null, lock);
        fenced = true;
        expect(() => process.kill(-pid, 0)).toThrow();
      } finally {
        if (!fenced) terminateGroup(pid);
        await rm(dir, { recursive: true, force: true });
      }
    });
  }
);
