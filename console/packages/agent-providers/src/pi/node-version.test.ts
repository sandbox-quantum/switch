import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { isTooOldForPi, parseNodeVersion, piNodeProblem } from './node-version';
import { checkPiSignIn } from './sign-in';

describe('the Node.js Pi needs', () => {
  it('reads node --version', () => {
    expect(parseNodeVersion('v22.19.0\n')).toEqual([22, 19, 0]);
    expect(parseNodeVersion('Usage: node')).toBeNull();
  });

  it('is 22.19 or newer', () => {
    expect(isTooOldForPi([22, 18, 9])).toBe(true);
    expect(isTooOldForPi([20, 20, 2])).toBe(true);
    expect(isTooOldForPi([22, 19, 0])).toBe(false);
    expect(isTooOldForPi([24, 0, 0])).toBe(false);
  });
});

describe.skipIf(process.platform === 'win32')('telling the person their Node.js is too old', () => {
  let dir: string;
  beforeEach(async () => {
    dir = await mkdtemp(join(tmpdir(), 'pi-node-'));
  });
  afterEach(async () => {
    await rm(dir, { recursive: true, force: true });
  });

  /** A `node` that says it is `version`, in a folder of its own for PATH. */
  async function node(version: string): Promise<string> {
    const path = join(dir, 'node');
    await writeFile(path, `#!/bin/sh\necho ${version}\n`, { mode: 0o700 });
    return path;
  }

  /** A `pi` whose first line is `shebang`, which records being run. */
  async function pi(shebang: string): Promise<string> {
    const path = join(dir, 'pi');
    await writeFile(path, `${shebang}\necho ran >> ${join(dir, 'runs')}\n`, { mode: 0o700 });
    return path;
  }

  it('names the node npm’s pi would run with, from PATH, when it is older than 22.19', async () => {
    await node('v20.20.2');
    expect(await piNodeProblem(await pi('#!/usr/bin/env node'), { PATH: dir })).toBe(
      'Pi needs Node.js 22.19.0 or newer, and the node it runs with on the execution machine is v20.20.2. Install a newer Node.js there, then check again.'
    );
  });

  it('asks the node a script names itself', async () => {
    const path = await node('v22.12.0');
    expect(await piNodeProblem(await pi(`#!${path}`), { PATH: '/nonexistent' })).toContain(
      'v22.12.0'
    );
  });

  it('says nothing for a new enough node', async () => {
    await node('v22.19.0');
    expect(await piNodeProblem(await pi('#!/usr/bin/env node'), { PATH: dir })).toBeNull();
  });

  it('says nothing for a pi that does not run on Node.js', async () => {
    await node('v18.0.0');
    expect(await piNodeProblem(await pi('#!/bin/sh'), { PATH: dir })).toBeNull();
  });

  it('says nothing when no node answers', async () => {
    expect(
      await piNodeProblem(await pi('#!/usr/bin/env node'), { PATH: '/nonexistent' })
    ).toBeNull();
  });

  it('is what the sign-in check says, without running Pi, and signing in would not help', async () => {
    await node('v20.20.2');
    const result = await checkPiSignIn({
      binaryPath: await pi('#!/usr/bin/env node'),
      cwd: dir,
      env: { PATH: dir },
    });
    expect(result).toMatchObject({ status: 'unknown', loginHelps: false });
    expect(result.message).toContain('Pi needs Node.js 22.19.0 or newer');
    await expect(readFile(join(dir, 'runs'), 'utf8')).rejects.toThrow();
  });
});
