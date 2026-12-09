import { describe, expect, it } from 'vitest';
import { PI_VERSION, plugin } from './index';

const hostDependency = plugin.capabilities.hostDependency;

function firstOption(platform: 'macos' | 'linux' | 'windows') {
  const option = hostDependency.installCommands?.[platform]?.[0];
  if (!option) throw new Error(`no install option declared for ${platform}`);
  return option;
}

describe('pi host dependency', () => {
  // A headless agent controller's user usually cannot write npm's default
  // global prefix on Linux, a system directory.
  it('installs the tested version into the user prefix on Linux', () => {
    expect(firstOption('linux')).toEqual({
      method: 'npm',
      command: `npm install -g --prefix "$HOME/.local" --ignore-scripts @earendil-works/pi-coding-agent@${PI_VERSION}`,
      updateCommand:
        'npm install -g --prefix "$HOME/.local" --ignore-scripts @earendil-works/pi-coding-agent@latest',
      uninstallCommand: 'npm uninstall -g --prefix "$HOME/.local" @earendil-works/pi-coding-agent',
      installedAt: ['.local/lib/node_modules/@earendil-works/pi-coding-agent/'],
      recommended: true,
    });
  });

  it.each(['macos', 'windows'] as const)(
    'installs the tested version globally on %s',
    (platform) => {
      expect(firstOption(platform).command).toBe(
        `npm install -g --ignore-scripts @earendil-works/pi-coding-agent@${PI_VERSION}`
      );
      expect(firstOption(platform).updateCommand).toBe(
        'npm install -g --ignore-scripts @earendil-works/pi-coding-agent@latest'
      );
    }
  );

  it('probes the pi binary and updates from npm', () => {
    expect(hostDependency.binaryNames).toEqual(['pi']);
    expect(hostDependency.updates).toMatchObject({
      releaseSource: { kind: 'npm', package: '@earendil-works/pi-coding-agent' },
    });
  });
});
