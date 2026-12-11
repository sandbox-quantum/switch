import { describe, expect, it } from 'vitest';
import {
  DROID_INSTALL_UNIX,
  DROID_INSTALL_WINDOWS,
  DROID_VERSION,
  droidUpdateCommand,
  plugin,
  provider,
} from './index';

const dependency = plugin.capabilities.hostDependency;

describe('Factory Droid host dependency', () => {
  it('looks for droid binary and specifies default versionArgs', () => {
    expect(dependency.binaryNames).toEqual(['droid']);
    expect(dependency.versionArgs ?? ['--version']).toEqual(['--version']);
  });

  it.each([
    ['macos', ''],
    ['linux', '--prefix "$HOME/.local" '],
    ['windows', ''],
  ] as const)('installs the tested version from npm on %s', (platform, prefix) => {
    const options = dependency.installCommands[platform] ?? [];
    expect(options.find((option) => option.recommended)).toMatchObject({
      method: 'npm',
      command: `npm install -g ${prefix}--include=optional @factory/cli@${DROID_VERSION}`,
      updateCommand: `npm install -g ${prefix}--include=optional @factory/cli@latest`,
    });
  });

  it.each([
    ['macos', DROID_INSTALL_UNIX],
    ['linux', DROID_INSTALL_UNIX],
    ['windows', DROID_INSTALL_WINDOWS],
  ] as const)("still offers Factory's installer on %s", (platform, command) => {
    expect(dependency.installCommands[platform]?.some((option) => option.command === command)).toBe(
      true
    );
  });

  it('knows a Factory script install by where it puts droid', () => {
    for (const platform of ['macos', 'linux'] as const)
      expect(
        dependency.installCommands[platform]?.find((option) => option.method === 'curl')
      ).toMatchObject({ installedAt: ['.local/bin/droid'] });
  });

  it('checks for updates against the npm package and offers no uninstall', () => {
    expect(dependency.updates).toMatchObject({
      releaseSource: { kind: 'npm', package: '@factory/cli' },
    });
    expect(dependency.uninstall).toBeUndefined();
  });

  it('offers homebrew cask for macos', () => {
    const macOptions = dependency.installCommands.macos ?? [];
    expect(macOptions.find((o) => o.method === 'homebrew')?.command).toBe(
      'brew install --cask droid'
    );
  });

  it('runs the Windows installer through PowerShell from either shell', () => {
    expect(DROID_INSTALL_WINDOWS).toContain('irm https://app.factory.ai/cli/windows | iex');
    expect(DROID_INSTALL_WINDOWS).not.toMatch(/[$%]/);
  });

  it('updates droid with its own update command', () => {
    expect(dependency.updates).toMatchObject({ update: { kind: 'cli', args: ['update'] } });
  });

  it('runs `droid update` for droid, wherever it is installed', () => {
    for (const binaryPath of [
      '/home/u/.local/bin/droid',
      'C:\\Users\\u\\AppData\\Local\\droid\\bin\\droid.exe',
    ])
      expect(droidUpdateCommand(binaryPath)).toEqual({
        command: binaryPath,
        args: ['update'],
      });
    expect(provider.behavior.hostDependency?.buildUpdateCommand).toBe(droidUpdateCommand);
  });
});
