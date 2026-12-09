import { describe, expect, it } from 'vitest';
import {
  GROK_BUILD_INSTALL_UNIX,
  GROK_BUILD_INSTALL_WINDOWS,
  GROK_BUILD_VERSION,
  plugin,
} from './index';

const dependency = plugin.capabilities.hostDependency;

describe('Grok Build host dependency', () => {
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

  it('updates past the pin with the CLI’s own update', () => {
    expect(dependency.updates).toMatchObject({
      kind: 'supported',
      update: { kind: 'cli', args: ['update'] },
    });
  });
});
