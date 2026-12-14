import { chmod, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, expect, it } from 'vitest';
import { cliHasFlag } from './cli-flag';
import { commandOnPath } from './provider-process';

const roots: string[] = [];
afterEach(async () => {
  for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
});

it.skipIf(process.platform === 'win32')(
  'says whether a CLI’s help names an option, asking once, and no when it cannot tell',
  async () => {
    const root = await mkdtemp(join(tmpdir(), 'cli-flag-'));
    roots.push(root);
    const cli = join(root, 'cli');
    const calls = join(root, 'calls');
    await writeFile(
      cli,
      `#!/bin/sh\necho x >> ${calls}\necho '  --skill <path>   Loads a skill'\necho '  --skills-off'\nexit 2\n`
    );
    await chmod(cli, 0o755);
    expect(await cliHasFlag(cli, ['--help'], '--skill', {})).toBe(true);
    expect(await cliHasFlag(cli, ['--help'], '--skill', {})).toBe(true);
    expect(await cliHasFlag(cli, ['--help'], '--skill-location', {})).toBe(false);
    expect(await cliHasFlag(join(root, 'missing'), ['--help'], '--skill', {})).toBe(false);
    // Asked once per binary, arguments and option.
    expect((await readFile(calls, 'utf8')).trim().split('\n')).toHaveLength(2);
  }
);

it.skipIf(process.platform === 'win32')(
  'asks the CLI each session’s PATH finds, not one name for all',
  async () => {
    const root = await mkdtemp(join(tmpdir(), 'cli-flag-'));
    roots.push(root);
    for (const [dir, help] of [
      ['old', '  --model <name>'],
      ['new', '  --add-dir <dir>'],
    ] as const) {
      await mkdir(join(root, dir));
      await writeFile(join(root, dir, 'probe-cli'), `#!/bin/sh\necho '${help}'\n`);
      await chmod(join(root, dir, 'probe-cli'), 0o755);
    }
    expect(
      await cliHasFlag('probe-cli', ['--help'], '--add-dir', { PATH: join(root, 'old') })
    ).toBe(false);
    expect(
      await cliHasFlag('probe-cli', ['--help'], '--add-dir', { PATH: join(root, 'new') })
    ).toBe(true);
  }
);

it('finds a CLI on Windows the way its launch does, through Path and PATHEXT', async () => {
  const found = await commandOnPath(
    'agy',
    { Path: 'C:\\tools', PATHEXT: '.EXE;.CMD' },
    'win32',
    (path) => path === 'C:\\tools\\agy.CMD'
  );
  expect(found).toBe('C:\\tools\\agy.CMD');
});
