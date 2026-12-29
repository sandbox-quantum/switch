import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  BLENDER_ADDON_MODULE,
  installBlenderAddon,
  isSupportedBlenderVersion,
  parseBlenderVersionOutput,
  probeBlenderExecutable,
  resolveBlenderAddonsDir,
  uninstallBlenderAddon,
} from './blender-discovery';
import { BLENDER_BRIDGE_PLUGIN_VERSION } from './protocol';

describe('blender-discovery', () => {
  const tempDirs: string[] = [];

  afterEach(async () => {
    for (const dir of tempDirs.splice(0)) {
      await rm(dir, { recursive: true, force: true });
    }
  });

  it('parses Blender --version stdout', () => {
    expect(parseBlenderVersionOutput('Blender 4.3.2\n\tbuild date: 2024-12-16')).toEqual({
      fullVersion: '4.3.2',
      majorMinor: '4.3',
    });
    expect(parseBlenderVersionOutput('not blender')).toBeNull();
  });

  it('resolves Blender addons dir across macOS, Windows, and Linux', () => {
    expect(resolveBlenderAddonsDir('4.3', 'darwin', '/Users/dev', {})).toBe(
      '/Users/dev/Library/Application Support/Blender/4.3/scripts/addons'
    );
    expect(
      resolveBlenderAddonsDir('4.3', 'win32', 'C:\\Users\\dev', {
        APPDATA: 'C:\\Users\\dev\\AppData\\Roaming',
      })
    ).toContain('Blender Foundation');
    expect(
      resolveBlenderAddonsDir('4.3', 'linux', '/home/dev', { XDG_CONFIG_HOME: '/home/dev/.cfg' })
    ).toBe('/home/dev/.cfg/blender/4.3/scripts/addons');
  });

  it('checks minimum supported Blender version and rejects 3.x executables', async () => {
    expect(isSupportedBlenderVersion('3.6')).toBe(false);
    expect(isSupportedBlenderVersion('4.0')).toBe(true);
    expect(isSupportedBlenderVersion('5.3')).toBe(true);
    expect(isSupportedBlenderVersion('bad')).toBe(false);

    const root = await mkdtemp(join(tmpdir(), 'switch-blender-ver-'));
    tempDirs.push(root);
    const oldExe = join(root, 'blender-36.sh');
    await writeFile(oldExe, '#!/bin/sh\necho "Blender 3.6.5"\n', { mode: 0o755 });
    expect(await probeBlenderExecutable(oldExe)).toBeNull();

    const failEnableExe = join(root, 'blender-fail.sh');
    await writeFile(
      failEnableExe,
      '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "Blender 4.2.0"; else exit 1; fi\n',
      { mode: 0o755 }
    );
    const srcDir = join(root, 'src-addon');
    const addonsDir = join(root, 'addons');
    await import('node:fs/promises').then((fs) => fs.mkdir(srcDir, { recursive: true }));
    await writeFile(join(srcDir, '__init__.py'), '# switch bridge\n', 'utf8');
    await expect(
      installBlenderAddon({
        sourceAddonDir: srcDir,
        addonsDir,
        executablePath: failEnableExe,
        enableInPreferences: true,
      })
    ).rejects.toThrow();
  });

  it('installs and uninstalls the Blender bridge addon with VERSION file', async () => {
    const root = await mkdtemp(join(tmpdir(), 'switch-blender-test-'));
    tempDirs.push(root);
    const srcDir = join(root, 'src-addon');
    const addonsDir = join(root, 'addons');
    await import('node:fs/promises').then((fs) => fs.mkdir(srcDir, { recursive: true }));
    await writeFile(join(srcDir, '__init__.py'), '# switch bridge\n', 'utf8');

    const installed = await installBlenderAddon({
      sourceAddonDir: srcDir,
      addonsDir,
      enableInPreferences: false,
    });

    expect(installed.version).toBe(BLENDER_BRIDGE_PLUGIN_VERSION);
    expect(installed.enabledInPreferences).toBe(false);
    const versionTxt = await readFile(join(addonsDir, BLENDER_ADDON_MODULE, 'VERSION'), 'utf8');
    expect(versionTxt.trim()).toBe(BLENDER_BRIDGE_PLUGIN_VERSION);

    await uninstallBlenderAddon(addonsDir);
    await expect(
      readFile(join(addonsDir, BLENDER_ADDON_MODULE, 'VERSION'), 'utf8')
    ).rejects.toThrow();
  });
});
