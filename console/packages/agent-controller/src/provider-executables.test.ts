import { describe, expect, it } from 'vitest';
import { UsageError } from './errors';
import { providerExecutables, providerExecutableVariable } from './provider-executables';

const PROVIDERS = ['claude', 'codex', 'mistral-vibe'];

describe('providerExecutables', () => {
  it('takes each --provider-executable, over the environment', () => {
    expect(
      providerExecutables(
        ['claude=/opt/bin/cf-claude-code', 'codex=codex-wrapper'],
        {
          SWITCH_CONTROLLER_CLAUDE_EXECUTABLE: '/usr/local/bin/claude',
          SWITCH_CONTROLLER_MISTRAL_VIBE_EXECUTABLE: ' /opt/vibe ',
        },
        PROVIDERS
      )
    ).toEqual({
      claude: '/opt/bin/cf-claude-code',
      codex: 'codex-wrapper',
      'mistral-vibe': '/opt/vibe',
    });
  });

  it('chooses none when nothing names one', () => {
    expect(
      providerExecutables([], { SWITCH_CONTROLLER_CLAUDE_EXECUTABLE: ' ' }, PROVIDERS)
    ).toEqual({});
  });

  it('keeps an = in the executable', () => {
    expect(providerExecutables(['claude=/opt/a=b/claude'], {}, PROVIDERS)).toEqual({
      claude: '/opt/a=b/claude',
    });
  });

  it('refuses a flag with no provider or executable, or a provider it does not run', () => {
    for (const flag of ['claude', '=/opt/claude', 'claude=', 'claude= '])
      expect(() => providerExecutables([flag], {}, PROVIDERS)).toThrow(UsageError);
    expect(() => providerExecutables(['gemini=/opt/gemini'], {}, PROVIDERS)).toThrow(
      /not a provider this controller runs/
    );
  });

  it('names each provider’s variable', () => {
    expect(providerExecutableVariable('claude')).toBe('SWITCH_CONTROLLER_CLAUDE_EXECUTABLE');
    expect(providerExecutableVariable('deepseek-harness')).toBe(
      'SWITCH_CONTROLLER_DEEPSEEK_HARNESS_EXECUTABLE'
    );
  });
});
