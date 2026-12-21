import { chmod, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, expect, it } from 'vitest';
import { cliHasFlag, cliVersionAtLeast } from './cli-flag';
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
    // Asked once per binary and arguments.
    expect((await readFile(calls, 'utf8')).trim().split('\n')).toHaveLength(1);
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

it.skipIf(process.platform === 'win32')(
  'compares the version a CLI prints with a minimum, an unknown one counting as too old',
  async () => {
    const root = await mkdtemp(join(tmpdir(), 'cli-flag-'));
    roots.push(root);
    for (const [name, printed] of [
      ['vibe-acp', 'vibe-acp 3.2.3'],
      ['old-cli', '1.0.99'],
      ['odd-cli', 'version unknown'],
    ] as const) {
      await writeFile(join(root, name), `#!/bin/sh\necho '${printed}'\n`);
      await chmod(join(root, name), 0o755);
    }
    const env = { PATH: root };
    expect(await cliVersionAtLeast('vibe-acp', ['--version'], '3.1.3', env)).toBe(true);
    expect(await cliVersionAtLeast('old-cli', ['--version'], '1.0.107', env)).toBe(false);
    expect(await cliVersionAtLeast('odd-cli', ['--version'], '0.0.1', env)).toBe(false);
  }
);
