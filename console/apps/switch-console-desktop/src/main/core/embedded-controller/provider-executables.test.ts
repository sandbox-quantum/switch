import type { HostDependencySelection } from '@switch-console/core/deps/runtime';
import { describe, expect, it } from 'vitest';
import type { IHostDependencyStore } from '@main/core/dependencies/host-dependency-store';
import { chosenProviderExecutables, providerExecutableArgs } from './provider-executables';

function store(selections: Record<string, HostDependencySelection>): IHostDependencyStore {
  return {
    getSelection: async (hostId, depId) =>
      hostId === 'local' ? (selections[depId] ?? null) : null,
    setSelection: async () => {},
  };
}

describe('chosenProviderExecutables', () => {
  it('takes a pinned installation, a path or a command, and nothing for a method or auto', async () => {
    expect(
      await chosenProviderExecutables(
        store({
          claude: { kind: 'path', path: '/opt/bin/cf-claude-code' },
          codex: { kind: 'pinned', realpath: '/usr/local/lib/codex/bin/codex' },
          opencode: { kind: 'cli', command: ' opencode-wrapper ' },
          cursor: { kind: 'method', method: 'npm' },
        }),
        ['claude', 'codex', 'opencode', 'cursor', 'pi']
      )
    ).toEqual({
      claude: '/opt/bin/cf-claude-code',
      codex: '/usr/local/lib/codex/bin/codex',
      opencode: 'opencode-wrapper',
    });
  });

  it('passes over an empty path', async () => {
    expect(
      await chosenProviderExecutables(store({ claude: { kind: 'path', path: ' ' } }), ['claude'])
    ).toEqual({});
  });
});

describe('providerExecutableArgs', () => {
  it('names each, in provider order', () => {
    expect(
      providerExecutableArgs({ codex: 'codex-wrapper', claude: '/opt/cf-claude-code' })
    ).toEqual([
      '--provider-executable',
      'claude=/opt/cf-claude-code',
      '--provider-executable',
      'codex=codex-wrapper',
    ]);
    expect(providerExecutableArgs({})).toEqual([]);
  });
});
