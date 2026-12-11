import { setGrokBuildEnabled } from '@switch-console/shared';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  CURSOR_INSTALL_WINDOWS,
  GROK_BUILD_INSTALL_UNIX,
  GROK_BUILD_INSTALL_WINDOWS,
  GROK_BUILD_VERSION,
  plugin,
} from './index';

const dependency = plugin.capabilities.hostDependency;

afterEach(() => {
  setGrokBuildEnabled(false);
});

describe('Cursor host dependency, with grok_build off', () => {
  it('is Cursor’s CLI, named as before', () => {
    expect(plugin.metadata).toMatchObject({
      name: 'Cursor',
      cliLabel: 'Cursor CLI',
      websiteUrl: 'https://cursor.com/docs/cli/overview',
    });
    expect(plugin.metadata.description).toMatch(/^Cursor's agent CLI/);
  });

  it('looks for the names Cursor’s CLI has, and not grok', () => {
    expect(dependency.binaryNames).toEqual(['agent', 'cursor-agent']);
  });

  it.each([
    ['macos', 'curl https://cursor.com/install -fsS | bash'],
    ['linux', 'curl https://cursor.com/install -fsS | bash'],
    ['windows', CURSOR_INSTALL_WINDOWS],
  ] as const)('installs Cursor’s CLI on %s', (platform, command) => {
    expect(dependency.installCommands[platform]?.[0]?.command).toBe(command);
  });

  it('updates through the package manager', () => {
    expect(dependency.updates).toMatchObject({
      kind: 'supported',
      update: { kind: 'package-manager' },
    });
  });

  it('is valid', () => {
    expect(plugin.validate()).toEqual([]);
  });
});

describe('Grok Build host dependency, with grok_build on', () => {
  beforeEach(() => {
    setGrokBuildEnabled(true);
  });

  it('is named Grok Build', () => {
    expect(plugin.metadata).toMatchObject({
      name: 'Grok Build',
      cliLabel: 'Grok Build (formerly Cursor)',
      websiteUrl: 'https://docs.x.ai/build/overview',
    });
  });

  it('looks for grok before the names Cursor used', () => {
    expect(dependency.binaryNames).toEqual(['grok', 'agent', 'cursor-agent']);
  });

  it.each([
    ['macos', GROK_BUILD_INSTALL_UNIX],
    ['linux', GROK_BUILD_INSTALL_UNIX],
    ['windows', GROK_BUILD_INSTALL_WINDOWS],
  ] as const)('installs the tested release on %s', (platform, command) => {
    expect(dependency.installCommands[platform]?.[0]?.command).toBe(command);
    expect(command).toContain(GROK_BUILD_VERSION);
  });

  it('pins through the installers’ own version argument', () => {
    expect(GROK_BUILD_VERSION).toMatch(/^\d+\.\d+\.\d+$/);
    expect(GROK_BUILD_INSTALL_UNIX).toBe(
      `curl -fsSL https://x.ai/cli/install.sh | bash -s ${GROK_BUILD_VERSION}`
    );
    expect(GROK_BUILD_INSTALL_WINDOWS).toContain(
      `[Environment]::SetEnvironmentVariable('GROK_VERSION', '${GROK_BUILD_VERSION}', 'Process')`
    );
  });

  it('runs its Windows install from cmd.exe and PowerShell alike', () => {
    const command = GROK_BUILD_INSTALL_WINDOWS;
    expect(command.startsWith('powershell -ExecutionPolicy ByPass -c "')).toBe(true);
    expect(command.endsWith('"')).toBe(true);
    expect(command.split('"')).toHaveLength(3);
    expect(command).not.toMatch(/[$%]/);
    expect(command).toContain('irm https://x.ai/cli/install.ps1 | iex');
  });

  it('updates past the pin with the CLI’s own update', () => {
    expect(dependency.updates).toMatchObject({
      kind: 'supported',
      update: { kind: 'cli', args: ['update'] },
    });
  });

  it('is valid', () => {
    expect(plugin.validate()).toEqual([]);
  });
});
