import { describe, expect, it, vi } from 'vitest';
import { allFeatureFlagsOff, type FeatureFlags } from '@shared/core/feature-flags/feature-flags';

vi.mock('@renderer/features/locations/components/add-agent-modal/give-machine-login', () => ({
  GiveMachineLogin: () => null,
}));

const { offersKeyForm } = await import('./this-computer-key-form');

const off: FeatureFlags = allFeatureFlagsOff();
const on: FeatureFlags = { ...off, additional_agent_providers: true };

describe('the key form on this computer', () => {
  it('is offered for no provider without additional_agent_providers, as before it', () => {
    for (const provider of [
      'claude',
      'codex',
      'opencode',
      'cursor',
      'antigravity',
      'pi',
      'copilot',
    ])
      expect(offersKeyForm(provider, off), provider).toBe(false);
  });

  it('is offered with the flag on for every provider that takes a key', () => {
    expect(offersKeyForm('claude', on)).toBe(true);
    expect(offersKeyForm('codex', on)).toBe(true);
    expect(offersKeyForm('pi', on)).toBe(true);
    expect(offersKeyForm('copilot', on)).toBe(true);
    // Antigravity takes a sign-in file or Vertex AI, never a key typed in.
    expect(offersKeyForm('antigravity', on)).toBe(false);
  });
});
