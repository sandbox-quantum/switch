import { setGrokBuildEnabled } from '@switch-console/shared';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getProvider } from '@shared/core/providers/agent-provider-registry';
import { getDependencyDescriptor } from '../dependencies/registry';
import { followGrokBuild } from './grok-build';
import './plugin-registry';

const ensureUserBinDirsInPath = vi.hoisted(() => vi.fn(() => []));
vi.mock('@main/utils/userEnv', () => ({ ensureUserBinDirsInPath }));

afterEach(() => {
  followGrokBuild(false);
  setGrokBuildEnabled(false);
  ensureUserBinDirsInPath.mockClear();
});

describe('followGrokBuild', () => {
  it('leaves the cursor provider Cursor’s CLI until a server turns grok_build on', () => {
    expect(getProvider('cursor')).toMatchObject({
      name: 'Cursor',
      cliLabel: 'Cursor CLI',
      loginCommand: 'agent login',
      support: { browserSignIn: { account: 'Cursor' } },
    });
    expect(getDependencyDescriptor('cursor')?.commands).toEqual(['agent', 'cursor-agent']);
    expect(followGrokBuild(false)).toBe(false);
    expect(ensureUserBinDirsInPath).not.toHaveBeenCalled();
  });

  it('makes the catalogue again with Grok Build, and looks in ~/.grok/bin, while it is on', () => {
    expect(followGrokBuild(true)).toBe(true);
    expect(getProvider('cursor')).toMatchObject({
      name: 'Grok Build',
      cliLabel: 'Grok Build (formerly Cursor)',
      loginCommand: 'grok login',
      support: { browserSignIn: { account: 'Grok or Cursor' } },
    });
    expect(getDependencyDescriptor('cursor')?.commands).toEqual(['grok', 'agent', 'cursor-agent']);
    expect(getDependencyDescriptor('cursor')?.installCommands?.linux?.[0]?.command).toContain(
      'https://x.ai/cli/install.sh'
    );
    expect(ensureUserBinDirsInPath).toHaveBeenCalledTimes(1);
    // Every other provider is as it was.
    expect(getProvider('codex')?.name).toBe('OpenAI Codex');

    expect(followGrokBuild(true)).toBe(false);
    expect(followGrokBuild(false)).toBe(true);
    expect(getProvider('cursor')?.name).toBe('Cursor');
    expect(getDependencyDescriptor('cursor')?.installCommands?.linux?.[0]?.command).toBe(
      'curl https://cursor.com/install -fsS | bash'
    );
  });
});
